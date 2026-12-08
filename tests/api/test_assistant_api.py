"""API tests for Phase 5 Batch 5 LangGraph Financial Assistant endpoint."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.assistant import get_agent_service
from app.infra.llm.client import GroqLLMClient, LLMToolCompletion
from app.main import app
from app.models.user import User
from app.modules.agent.service import FinancialAgentService
from app.modules.ai_tools.registry import FinancialToolRegistry
from app.modules.ai_tools.schemas import ToolInvocationResult


class _FakeSession:
    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_assistant_ask_endpoint_runs_food_comparison_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(id=uuid.uuid4(), email="ask@example.com", full_name="Ask User", is_active=True)
    fake_session: Any = _FakeSession()

    async def _fake_invoke(
        self: FinancialToolRegistry,
        *,
        user: User,
        session: Any,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> ToolInvocationResult:
        _ = (self, user, session)
        assert tool_name == "compare_spending_periods"
        assert (arguments or {}).get("category") == "food"
        return ToolInvocationResult(
            tool_name="compare_spending_periods",
            data_source="sql_ledger",
            executed_at=datetime.now(UTC),
            source_summary="PostgreSQL canonical ledger two-period spend comparison",
            data={
                "comparisons_by_currency": [
                    {
                        "currency": "INR",
                        "current_gross_expense": "2000.00",
                        "previous_gross_expense": "1500.00",
                        "delta_amount": "500.00",
                        "delta_percent": "33.33",
                        "spent_more": True,
                        "spent_less": False,
                    }
                ]
            },
        )

    monkeypatch.setattr(FinancialToolRegistry, "invoke", _fake_invoke)

    class _FoodCompareLLM(GroqLLMClient):
        def __init__(self) -> None:
            super().__init__(api_key="test-key")
            self.step = 0

        async def chat_with_tools(
            self,
            *,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            tool_choice: str | dict[str, Any] | None = "auto",
            temperature: float = 0.0,
        ) -> LLMToolCompletion:
            _ = (messages, tools, tool_choice, temperature)
            self.step += 1
            if self.step == 1:
                tc = [
                    {
                        "id": "call_cmp",
                        "type": "function",
                        "function": {
                            "name": "compare_spending_periods",
                            "arguments": '{"category": "food"}',
                        },
                    }
                ]
                return LLMToolCompletion(
                    content=None,
                    tool_calls=tc,
                    raw_message={"role": "assistant", "tool_calls": tc},
                )
            answer = (
                "You spent INR 2,000.00 on Food and dining last month compared to "
                "INR 1,500.00 the month before (+INR 500.00, +33.33%), so yes, you spent more."
            )
            return LLMToolCompletion(
                content=answer,
                tool_calls=[],
                raw_message={"role": "assistant", "content": answer},
            )

    agent_svc = FinancialAgentService(fake_session, llm_client=_FoodCompareLLM())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_agent_service] = lambda: agent_svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/api/v1/assistant/ask",
                json={
                    "question": (
                        "How much did I spend on food last month, and did I spend "
                        "more than the month before?"
                    ),
                    "include_trace": True,
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["intent"] == "sql_ledger"
            assert data["grounded"] is True
            assert data["confidence"] == "high"
            assert data["used_tools"] == ["compare_spending_periods"]
            assert data["tool_calls_count"] == 1
            assert "INR 2,000.00" in data["answer"]
            assert len(data["trace"]) == 1
    finally:
        app.dependency_overrides.clear()
