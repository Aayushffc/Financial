"""Unit tests for Phase 5 Batch 5 LangGraph agent orchestration and tool routing."""

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.core.exceptions import ExternalServiceError, UnauthorizedError
from app.infra.llm.client import GroqLLMClient, LLMToolCompletion
from app.models.financial_document import DocumentSourceOrigin, FinancialDocumentType
from app.models.user import User
from app.modules.agent.dev_graph import graph as studio_graph
from app.modules.agent.schemas import AgentQuestionRequest
from app.modules.agent.service import FinancialAgentService
from app.modules.ai_tools.registry import FinancialToolRegistry
from app.modules.ai_tools.schemas import ToolInvocationResult


class _DummySession:
    async def commit(self) -> None:
        return None


def test_studio_graph_exposes_agent_workflow_nodes() -> None:
    node_names = set(studio_graph.get_graph().nodes)
    assert {"initialize", "planner", "execute_tools", "finalize"} <= node_names
    assert set(studio_graph.get_input_jsonschema()["properties"]) == {"question", "max_steps"}
    assert set(studio_graph.get_context_jsonschema()["properties"]) == {"user_email"}


@pytest.mark.asyncio
async def test_studio_graph_requires_user_email_before_database_access() -> None:
    with pytest.raises(UnauthorizedError, match="context.user_email"):
        await studio_graph.ainvoke({"question": "What is my account balance?"})


@pytest.mark.asyncio
async def test_groq_chat_with_tools_parses_tool_calls_and_final_answer() -> None:
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        if calls == 1:
            assert "tools" in body
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_account_balances",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "Liquid balance is Rs 50,000.",
                        },
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        client = GroqLLMClient(api_key="test-key", http_client=http_client)
        first = await client.chat_with_tools(
            messages=[{"role": "user", "content": "What is my balance?"}],
            tools=[{"type": "function", "function": {"name": "get_account_balances"}}],
        )
        assert len(first.tool_calls) == 1
        second = await client.chat_with_tools(
            messages=[{"role": "user", "content": "Done"}],
            tools=None,
            tool_choice=None,
        )
        assert second.content == "Liquid balance is Rs 50,000."


@pytest.mark.asyncio
async def test_langgraph_agent_coordinates_hybrid_sql_and_rag_with_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(id=uuid.uuid4(), email="lg@example.com", full_name="LG User", is_active=True)
    session: Any = _DummySession()

    async def _fake_invoke(
        self: FinancialToolRegistry,
        *,
        user: User,
        session: Any,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> ToolInvocationResult:
        _ = (self, user, session, arguments)
        if tool_name == "get_credit_cards_summary":
            return ToolInvocationResult(
                tool_name="get_credit_cards_summary",
                data_source="sql_ledger",
                executed_at=datetime.now(UTC),
                source_summary="PostgreSQL credit card ledger (1 card)",
                data={"cards": [{"current_outstanding": "18450.00"}]},
            )
        assert tool_name == "search_financial_documents"
        return ToolInvocationResult(
            tool_name="search_financial_documents",
            data_source="document_rag",
            executed_at=datetime.now(UTC),
            source_summary="Document RAG hybrid search (1 cited section)",
            warnings=["RAG evidence only."],
            data={
                "question": "annual maintenance fee",
                "sufficient_evidence": True,
                "citations": [
                    {
                        "citation_label": "C1",
                        "document_id": str(uuid.uuid4()),
                        "document_title": "HDFC Card Statement",
                        "document_type": FinancialDocumentType.CREDIT_CARD_STATEMENT.value,
                        "source_origin": DocumentSourceOrigin.STATEMENT_PDF.value,
                        "document_date": datetime(2026, 3, 31, tzinfo=UTC).isoformat(),
                        "chunk_id": str(uuid.uuid4()),
                        "chunk_index": 1,
                        "section_type": "fee_information",
                        "page_number": 2,
                        "excerpt": "Annual maintenance fee Rs 590 applies.",
                        "relevance_score": 0.92,
                    }
                ],
                "evidence_boundary_note": "RAG evidence only.",
            },
        )

    monkeypatch.setattr(FinancialToolRegistry, "invoke", _fake_invoke)

    class _StubLLMClient(GroqLLMClient):
        def __init__(self) -> None:
            super().__init__(api_key="test-key")
            self.turns = 0

        async def chat_with_tools(
            self,
            *,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            tool_choice: str | dict[str, Any] | None = "auto",
            temperature: float = 0.0,
        ) -> LLMToolCompletion:
            _ = (tools, tool_choice, temperature)
            self.turns += 1
            if self.turns == 1:
                tool_calls = [
                    {
                        "id": "tc_sql",
                        "type": "function",
                        "function": {
                            "name": "get_credit_cards_summary",
                            "arguments": "{}",
                        },
                    },
                    {
                        "id": "tc_rag",
                        "type": "function",
                        "function": {
                            "name": "search_financial_documents",
                            "arguments": '{"question": "annual maintenance fee"}',
                        },
                    },
                ]
                return LLMToolCompletion(
                    content=None,
                    tool_calls=tool_calls,
                    raw_message={"role": "assistant", "tool_calls": tool_calls},
                )
            tool_messages = [m for m in messages if m.get("role") == "tool"]
            assert len(tool_messages) == 2
            return LLMToolCompletion(
                content=(
                    "Your credit card balance is Rs 18,450.00, and HDFC Card Statement "
                    "states an annual maintenance fee of Rs 590 [C1]."
                ),
                tool_calls=[],
                raw_message={
                    "role": "assistant",
                    "content": "Done",
                },
            )

    svc = FinancialAgentService(session, llm_client=_StubLLMClient())
    resp = await svc.ask(
        user,
        AgentQuestionRequest(
            question="What is my card balance and what does my statement say about annual fees?",
            max_steps=4,
            include_trace=True,
        ),
    )

    assert resp.intent == "hybrid"
    assert resp.grounded is True
    assert resp.confidence == "medium"
    assert resp.used_tools == ["get_credit_cards_summary", "search_financial_documents"]
    assert resp.tool_calls_count == 2
    assert len(resp.citations) == 1
    assert resp.citations[0].citation_label == "C1"
    assert any("[C1] HDFC Card Statement (fee_information, p.2)" in s for s in resp.sources)


@pytest.mark.asyncio
async def test_langgraph_agent_recovers_from_bad_tool_args_and_respects_max_steps() -> None:
    user = User(id=uuid.uuid4(), email="guard@example.com", full_name="Guard", is_active=True)
    session: Any = _DummySession()

    class _LoopingStubLLM(GroqLLMClient):
        def __init__(self) -> None:
            super().__init__(api_key="test-key")
            self.calls = 0

        async def chat_with_tools(
            self,
            *,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            tool_choice: str | dict[str, Any] | None = "auto",
            temperature: float = 0.0,
        ) -> LLMToolCompletion:
            _ = (messages, tool_choice, temperature)
            self.calls += 1
            if tools is not None:
                tc = [
                    {
                        "id": "bad_call",
                        "type": "function",
                        "function": {
                            "name": "get_spending_summary",
                            "arguments": "{not-valid-json",
                        },
                    }
                ]
                return LLMToolCompletion(
                    content=None,
                    tool_calls=tc,
                    raw_message={"role": "assistant", "tool_calls": tc},
                )
            return LLMToolCompletion(
                content="Reached step budget after invalid tool call.",
                tool_calls=[],
                raw_message={"role": "assistant", "content": "Done"},
            )

    svc = FinancialAgentService(session, llm_client=_LoopingStubLLM())
    resp = await svc.ask(
        user,
        AgentQuestionRequest(question="How much did I spend?", max_steps=1),
    )
    assert resp.tool_calls_count == 1
    assert resp.trace[0].success is False
    assert resp.grounded is False
    assert resp.confidence == "low"
    assert "Reached step budget" in resp.answer

    unconfigured = FinancialAgentService(session, llm_client=GroqLLMClient(api_key=""))
    with pytest.raises(ExternalServiceError, match="Groq API key"):
        await unconfigured.ask(user, AgentQuestionRequest(question="Hi"))
