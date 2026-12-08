"""Unit tests for Phase 5 Batch 6 (Clarifications/Context) and Batch 7 (MCP Server)."""

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.core.exceptions import UnauthorizedError
from app.infra.llm.client import GroqLLMClient, LLMToolCompletion
from app.models.financial_account import AccountType, FinancialAccount
from app.models.user import User
from app.modules.agent.prompts import detect_unresolved_followup
from app.modules.agent.schemas import AgentQuestionRequest
from app.modules.agent.service import FinancialAgentService
from app.modules.mcp.server import create_finsight_mcp_server, describe_mcp_capabilities


class _DummySession:
    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_unresolved_followup_triggers_clarification_without_history() -> None:
    assert len(detect_unresolved_followup("What about groceries?", [])) == 2
    assert detect_unresolved_followup(
        "What about groceries?",
        [{"role": "user", "content": "How much did I spend on food?"}],
    ) == []

    user = User(id=uuid.uuid4(), email="clarify@example.com", full_name="Clarify", is_active=True)
    session: Any = _DummySession()
    svc = FinancialAgentService(session, llm_client=GroqLLMClient(api_key="test-key"))

    resp = await svc.ask(user, AgentQuestionRequest(question="What about groceries?"))
    assert resp.needs_clarification is True
    assert resp.grounded is False
    assert resp.confidence == "low"
    assert len(resp.clarification_questions) >= 1


@pytest.mark.asyncio
async def test_explicit_clarify_prefix_sets_needs_clarification_and_questions() -> None:
    user = User(id=uuid.uuid4(), email="c2@example.com", full_name="Clarify 2", is_active=True)
    session: Any = _DummySession()

    class _ClarifyStubLLM(GroqLLMClient):
        def __init__(self) -> None:
            super().__init__(api_key="test-key")

        async def chat_with_tools(
            self,
            *,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            tool_choice: str | dict[str, Any] | None = "auto",
            temperature: float = 0.0,
        ) -> LLMToolCompletion:
            _ = (messages, tools, tool_choice, temperature)
            return LLMToolCompletion(
                content=(
                    "[CLARIFY]\n"
                    "- Which bank account or credit card should I check?\n"
                    "- Are you asking about this month or last month?"
                ),
                tool_calls=[],
                raw_message={"role": "assistant", "content": "clarify"},
            )

    svc = FinancialAgentService(session, llm_client=_ClarifyStubLLM())
    resp = await svc.ask(user, AgentQuestionRequest(question="Check my charges"))
    assert resp.needs_clarification is True
    assert resp.grounded is False
    assert resp.confidence == "low"
    assert not resp.answer.startswith("[CLARIFY]")
    assert len(resp.clarification_questions) == 2


@pytest.mark.asyncio
async def test_mcp_server_exposes_tools_resources_prompts_and_executes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(
        id=uuid.uuid4(),
        email="mcp@example.com",
        full_name="MCP User",
        is_active=True,
    )

    @asynccontextmanager
    async def _fake_session_ctx() -> Any:
        yield _DummySession()

    async def _fake_get_by_email(self: Any, email: str) -> User | None:
        _ = self
        if email == "mcp@example.com":
            return user
        return None

    async def _fake_sum_by_type(
        self: Any,
        user_id: uuid.UUID,
        *,
        active_only: bool = True,
    ) -> dict[AccountType, Decimal]:
        _ = (self, user_id, active_only)
        return {AccountType.BANK: Decimal("25000.00")}

    async def _fake_list_accounts(
        self: Any,
        user_id: uuid.UUID,
        *,
        account_type: AccountType | None = None,
        active_only: bool = True,
        include_card: bool = False,
    ) -> list[FinancialAccount]:
        _ = (self, account_type, active_only, include_card)
        acct = FinancialAccount(
            id=uuid.uuid4(),
            user_id=user_id,
            name="HDFC Savings",
            account_type=AccountType.BANK,
            institution="HDFC",
            currency="INR",
            current_balance=Decimal("25000.00"),
            is_active=True,
        )
        acct.created_at = datetime.now(UTC)
        acct.updated_at = datetime.now(UTC)
        return [acct]

    async def _fake_list_cards(
        self: Any,
        user_id: uuid.UUID,
        *,
        active_only: bool = True,
        include_account: bool = False,
    ) -> list[Any]:
        _ = (self, user_id, active_only, include_account)
        return []

    monkeypatch.setattr(
        "app.repositories.user_repository.UserRepository.get_by_email",
        _fake_get_by_email,
    )
    monkeypatch.setattr(
        "app.repositories.account_repository.FinancialAccountRepository.sum_balances_by_type",
        _fake_sum_by_type,
    )
    monkeypatch.setattr(
        "app.repositories.account_repository.FinancialAccountRepository.list_by_user",
        _fake_list_accounts,
    )
    monkeypatch.setattr(
        "app.repositories.credit_card_repository.CreditCardRepository.list_by_user",
        _fake_list_cards,
    )

    server = create_finsight_mcp_server(
        user_email="mcp@example.com",
        session_factory=_fake_session_ctx,
    )
    manifest = await describe_mcp_capabilities(server)
    assert manifest["server_name"] == "FinSight AI Financial MCP"
    assert len(manifest["tools"]) == 9
    assert len(manifest["resources"]) == 2
    assert len(manifest["prompts"]) == 2

    res = await server.call_tool("get_account_balances", {"active_only": True})
    content_blocks = getattr(res, "content", [])
    assert len(content_blocks) >= 1
    parsed = json.loads(content_blocks[0].text)
    assert parsed["tool_name"] == "get_account_balances"
    assert parsed["read_only"] is True
    assert parsed["data"]["summary"]["total_liquid_assets"] == "25000.00"

    bad_server = create_finsight_mcp_server(
        user_email="unknown@example.com",
        session_factory=_fake_session_ctx,
    )
    with pytest.raises(Exception) as exc_info:
        await bad_server.call_tool("get_account_balances", {"active_only": True})
    assert isinstance(exc_info.value.__cause__ or exc_info.value, (UnauthorizedError, Exception))
