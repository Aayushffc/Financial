"""Unit tests for Phase 5 Batch 4 Financial AI Tool Layer."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.core.exceptions import DomainValidationError, NotFoundError
from app.models.user import User
from app.modules.ai_tools.registry import (
    FinancialToolRegistry,
    _default_comparison_windows,
    resolve_category_filter,
)


class _DummySession:
    async def commit(self) -> None:
        return None


def test_tool_registry_lists_only_read_only_tools_and_openai_schemas() -> None:
    registry = FinancialToolRegistry()
    catalog = registry.list_definitions()
    assert catalog.total == 9
    assert all(tool.read_only is True for tool in catalog.tools)

    names = {tool.name for tool in catalog.tools}
    assert {
        "get_account_balances",
        "get_credit_cards_summary",
        "get_spending_summary",
        "compare_spending_periods",
        "search_transactions",
        "get_recurring_and_upcoming",
        "get_reconciliation_and_review_status",
        "list_merchants_summary",
        "search_financial_documents",
    } == names

    openai_tools = registry.to_openai_tools()
    assert len(openai_tools) == 9
    for item in openai_tools:
        assert item["type"] == "function"
        assert "parameters" in item["function"]


def test_category_synonym_resolution_and_default_comparison_windows() -> None:
    assert resolve_category_filter("food") == "Food and dining"
    assert resolve_category_filter("Utilities") == "Rent and utilities"
    assert resolve_category_filter("Healthcare") == "Healthcare"
    assert resolve_category_filter("  ") is None

    ref = datetime(2026, 3, 18, 12, 0, tzinfo=UTC)
    (curr_start, curr_end), (prev_start, prev_end) = _default_comparison_windows(ref)
    assert curr_start == datetime(2026, 2, 1, 0, 0, 0, tzinfo=UTC)
    assert curr_end.month == 2 and curr_end.day == 28
    assert prev_start == datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    assert prev_end.month == 1 and prev_end.day == 31


@pytest.mark.asyncio
async def test_tool_registry_rejects_user_id_injection_and_invalid_bounds() -> None:
    registry = FinancialToolRegistry()
    user = User(id=uuid.uuid4(), email="ai@example.com", full_name="AI User", is_active=True)
    session: Any = _DummySession()

    with pytest.raises(DomainValidationError, match="user_id"):
        await registry.invoke(
            user=user,
            session=session,
            tool_name="get_account_balances",
            arguments={"user_id": str(uuid.uuid4())},
        )

    with pytest.raises(NotFoundError, match="Unknown AI financial tool"):
        await registry.invoke(
            user=user,
            session=session,
            tool_name="delete_all_transactions",
            arguments={},
        )

    with pytest.raises(DomainValidationError, match="Invalid arguments"):
        await registry.invoke(
            user=user,
            session=session,
            tool_name="search_transactions",
            arguments={"limit": 500},
        )


@pytest.mark.asyncio
async def test_compare_spending_periods_calculates_delta_and_multicurrency_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = FinancialToolRegistry()
    user = User(id=uuid.uuid4(), email="cmp@example.com", full_name="Cmp User", is_active=True)
    session: Any = _DummySession()

    calls: list[datetime] = []

    async def _fake_summarize(
        self: Any,
        user_id: uuid.UUID,
        *,
        start_at: datetime,
        end_at: datetime,
        account_id: uuid.UUID | None = None,
        category: str | None = None,
        merchant_query: str | None = None,
    ) -> dict[str, object]:
        _ = (self, user_id, end_at, account_id, merchant_query)
        assert category == "Food and dining"
        calls.append(start_at)
        if start_at.month == 2:
            return {
                "by_currency": [
                    {
                        "currency": "INR",
                        "gross_expense": Decimal("4500.00"),
                        "refund_total": Decimal("0.00"),
                        "net_expense": Decimal("4500.00"),
                        "income_total": Decimal("0.00"),
                        "transaction_count": 6,
                    },
                    {
                        "currency": "USD",
                        "gross_expense": Decimal("25.00"),
                        "refund_total": Decimal("0.00"),
                        "net_expense": Decimal("25.00"),
                        "income_total": Decimal("0.00"),
                        "transaction_count": 1,
                    },
                ],
                "by_category": [],
                "top_merchants": [],
            }
        return {
            "by_currency": [
                {
                    "currency": "INR",
                    "gross_expense": Decimal("3000.00"),
                    "refund_total": Decimal("0.00"),
                    "net_expense": Decimal("3000.00"),
                    "income_total": Decimal("0.00"),
                    "transaction_count": 4,
                },
            ],
            "by_category": [],
            "top_merchants": [],
        }

    monkeypatch.setattr(
        "app.repositories.transaction_repository.TransactionRepository.summarize_spending",
        _fake_summarize,
    )

    result = await registry.invoke(
        user=user,
        session=session,
        tool_name="compare_spending_periods",
        arguments={
            "current_start": "2026-02-01T00:00:00Z",
            "current_end": "2026-02-28T23:59:59Z",
            "previous_start": "2026-01-01T00:00:00Z",
            "previous_end": "2026-01-31T23:59:59Z",
            "category": "food",
        },
    )
    assert len(calls) == 2
    assert result.read_only is True
    assert result.warnings and "Multiple currencies present" in result.warnings[0]
    inr_cmp = next(
        row for row in result.data["comparisons_by_currency"] if row["currency"] == "INR"
    )
    assert inr_cmp["current_gross_expense"] == "4500.00"
    assert inr_cmp["previous_gross_expense"] == "3000.00"
    assert inr_cmp["delta_amount"] == "1500.00"
    assert inr_cmp["delta_percent"] == "50.00"
    assert inr_cmp["spent_more"] is True
