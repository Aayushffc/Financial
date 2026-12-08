"""API tests for Phase 5 Batch 6 Conversations & Batch 7 MCP Manifest endpoints."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.assistant import get_conversation_service
from app.infra.llm.client import GroqLLMClient, LLMToolCompletion
from app.main import app
from app.models.conversation import AssistantConversation, AssistantMessage
from app.models.user import User
from app.modules.agent.conversation_service import ConversationService
from app.modules.agent.service import FinancialAgentService
from app.modules.ai_tools.registry import FinancialToolRegistry
from app.modules.ai_tools.schemas import ToolInvocationResult


class _FakeSession:
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None


def _stamp(obj: Any) -> Any:
    now = datetime.now(UTC)
    if getattr(obj, "id", None) is None:
        obj.id = uuid.uuid4()
    if getattr(obj, "created_at", None) is None:
        obj.created_at = now
    obj.updated_at = now
    return obj


class _FakeConvRepo:
    def __init__(self) -> None:
        self.conversations: dict[uuid.UUID, AssistantConversation] = {}
        self.messages: list[AssistantMessage] = []

    async def add(self, conv: AssistantConversation) -> AssistantConversation:
        _stamp(conv)
        if not getattr(conv, "context_summary", None):
            conv.context_summary = {}
        self.conversations[conv.id] = conv
        return conv

    async def flush(self) -> None:
        return None

    async def refresh(self, conv: AssistantConversation, *, attribute_names: list[str]) -> None:
        _ = attribute_names
        conv.updated_at = datetime.now(UTC)

    async def get_by_id_for_user(
        self,
        conversation_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_messages: bool = True,
    ) -> AssistantConversation | None:
        conv = self.conversations.get(conversation_id)
        if conv is None or conv.user_id != user_id:
            return None
        if include_messages:
            conv.messages = [m for m in self.messages if m.conversation_id == conv.id]
        return conv

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AssistantConversation], int]:
        rows = [
            c
            for c in self.conversations.values()
            if c.user_id == user_id and (include_archived or not c.is_archived)
        ]
        return rows[offset : offset + limit], len(rows)

    async def list_recent_messages(
        self,
        conversation_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        limit: int = 12,
    ) -> list[AssistantMessage]:
        rows = [
            m
            for m in self.messages
            if m.conversation_id == conversation_id and m.user_id == user_id
        ]
        return rows[-limit:]

    async def add_message(self, message: AssistantMessage) -> AssistantMessage:
        _stamp(message)
        self.messages.append(message)
        return message


@pytest.mark.asyncio
async def test_assistant_conversations_multiturn_chat_and_mcp_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(id=uuid.uuid4(), email="chat@example.com", full_name="Chat User", is_active=True)
    fake_session: Any = _FakeSession()
    fake_repo: Any = _FakeConvRepo()

    async def _fake_invoke(
        self: FinancialToolRegistry,
        *,
        user: User,
        session: Any,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> ToolInvocationResult:
        _ = (self, user, session)
        cat = (arguments or {}).get("category", "food")
        return ToolInvocationResult(
            tool_name=tool_name,
            data_source="sql_ledger",
            executed_at=datetime.now(UTC),
            source_summary=f"SQL summary for {cat}",
            data={"category": cat, "total": "2400.00"},
        )

    monkeypatch.setattr(FinancialToolRegistry, "invoke", _fake_invoke)

    class _MultiTurnStubLLM(GroqLLMClient):
        def __init__(self) -> None:
            super().__init__(api_key="test-key")
            self.seen_histories: list[int] = []
            self.call_count = 0

        async def chat_with_tools(
            self,
            *,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            tool_choice: str | dict[str, Any] | None = "auto",
            temperature: float = 0.0,
        ) -> LLMToolCompletion:
            _ = (tools, tool_choice, temperature)
            self.call_count += 1
            if not any(m.get("role") == "tool" for m in messages[-(2):]):
                prior_non_sys = [m for m in messages[:-1] if m.get("role") in ("user", "assistant")]
                self.seen_histories.append(len(prior_non_sys))
                tc = [
                    {
                        "id": f"tc_{self.call_count}",
                        "type": "function",
                        "function": {
                            "name": "get_spending_summary",
                            "arguments": (
                                '{"category": "groceries"}'
                                if prior_non_sys
                                else '{"category": "food"}'
                            ),
                        },
                    }
                ]
                return LLMToolCompletion(
                    content=None,
                    tool_calls=tc,
                    raw_message={"role": "assistant", "tool_calls": tc},
                )
            ans = "You spent INR 2,400.00 in that category."
            return LLMToolCompletion(
                content=ans,
                tool_calls=[],
                raw_message={"role": "assistant", "content": ans},
            )

    llm_stub = _MultiTurnStubLLM()
    agent_svc = FinancialAgentService(fake_session, llm_client=llm_stub)
    conv_svc = ConversationService(fake_session, agent_service=agent_svc)
    conv_svc.repo = fake_repo

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_conversation_service] = lambda: conv_svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # Turn 1 creates a new persistent conversation
            t1 = await client.post(
                "/api/v1/assistant/chat",
                json={"question": "How much did I spend on food last month?"},
            )
            assert t1.status_code == 200
            t1_data = t1.json()
            conv_id = t1_data["conversation_id"]
            assert t1_data["history_turns_used"] == 0
            assert t1_data["assistant_message"]["grounded"] is True

            # Turn 2 passes follow-up pronoun resolved using persisted Turn 1 history
            t2 = await client.post(
                "/api/v1/assistant/chat",
                json={
                    "conversation_id": conv_id,
                    "question": "What about groceries?",
                },
            )
            assert t2.status_code == 200
            t2_data = t2.json()
            assert t2_data["history_turns_used"] == 2
            assert t2_data["agent_response"]["needs_clarification"] is False
            assert llm_stub.seen_histories == [0, 2]

            # Fetch full persisted conversation history
            detail = await client.get(f"/api/v1/assistant/conversations/{conv_id}")
            assert detail.status_code == 200
            detail_data = detail.json()
            assert len(detail_data["messages"]) == 4
            assert detail_data["context_summary"]["turn_count"] == 2

            # Archive conversation
            arch = await client.delete(f"/api/v1/assistant/conversations/{conv_id}")
            assert arch.status_code == 200
            assert arch.json()["is_archived"] is True

            # Inspect MCP manifest endpoint
            mcp_resp = await client.get("/api/v1/mcp/manifest")
            assert mcp_resp.status_code == 200
            manifest = mcp_resp.json()
            assert manifest["server_name"] == "FinSight AI Financial MCP"
            assert manifest["read_only"] is True
            assert len(manifest["tools"]) == 9
            assert len(manifest["resources"]) == 2
            assert len(manifest["prompts"]) == 2
    finally:
        app.dependency_overrides.clear()
