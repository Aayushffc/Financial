"""Unit tests for Phase 3 schemas, billing-cycle calculation, and balance summaries."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from app.models.credit_card import CardNetwork, CreditCard
from app.models.financial_account import AccountType, FinancialAccount
from app.models.transaction import (
    PaymentMethod,
    TransactionDirection,
    TransactionKind,
)
from app.models.user import User
from app.schemas.credit_card import CreditCardCreate
from app.schemas.transaction import TransactionCreate
from app.services.account_service import AccountService
from app.services.credit_card_service import compute_billing_cycle


class TestBillingCycleCalculation:
    """Deterministic unit tests for credit card billing cycles and due dates."""

    def test_mid_cycle_before_statement_day(self) -> None:
        window = compute_billing_cycle(
            statement_day=15,
            payment_due_day=5,
            as_of=date(2026, 3, 10),
        )
        assert window.cycle_start == datetime(2026, 2, 16, 0, 0, 0, tzinfo=UTC)
        assert window.cycle_end == datetime(2026, 3, 15, 23, 59, 59, 999999, tzinfo=UTC)
        assert window.next_statement_date == date(2026, 3, 15)
        assert window.next_due_date == date(2026, 4, 5)

    def test_after_statement_day_before_upcoming_due_date(self) -> None:
        window = compute_billing_cycle(
            statement_day=10,
            payment_due_day=28,
            as_of=date(2026, 3, 15),
        )
        assert window.cycle_start == datetime(2026, 3, 11, 0, 0, 0, tzinfo=UTC)
        assert window.cycle_end == datetime(2026, 4, 10, 23, 59, 59, 999999, tzinfo=UTC)
        assert window.next_statement_date == date(2026, 4, 10)
        assert window.next_due_date == date(2026, 3, 28)

    def test_short_month_clamps_statement_day_31_in_february(self) -> None:
        non_leap = compute_billing_cycle(
            statement_day=31,
            payment_due_day=20,
            as_of=date(2026, 2, 14),
        )
        assert non_leap.cycle_start == datetime(2026, 2, 1, 0, 0, 0, tzinfo=UTC)
        assert non_leap.cycle_end == datetime(2026, 2, 28, 23, 59, 59, 999999, tzinfo=UTC)
        assert non_leap.next_statement_date == date(2026, 2, 28)
        assert non_leap.next_due_date == date(2026, 2, 20)

        leap = compute_billing_cycle(
            statement_day=31,
            payment_due_day=20,
            as_of=date(2024, 2, 14),
        )
        assert leap.next_statement_date == date(2024, 2, 29)

    def test_year_rollover_december_to_january(self) -> None:
        window = compute_billing_cycle(
            statement_day=20,
            payment_due_day=8,
            as_of=date(2026, 12, 25),
        )
        assert window.cycle_start == datetime(2026, 12, 21, 0, 0, 0, tzinfo=UTC)
        assert window.cycle_end == datetime(2027, 1, 20, 23, 59, 59, 999999, tzinfo=UTC)
        assert window.next_due_date == date(2027, 1, 8)


class TestLedgerSchemaValidation:
    """Validate security and domain constraints on CreditCard and Transaction schemas."""

    @pytest.mark.parametrize("bad_digits", ["123", "12345", "12ab", "4111222233334444", "xxxx"])
    def test_credit_card_rejects_non_four_digit_or_full_pan(self, bad_digits: str) -> None:
        with pytest.raises(ValidationError):
            CreditCardCreate(
                account_name="HDFC Millennia",
                last_four_digits=bad_digits,
                credit_limit=Decimal("100000.00"),
                statement_day=15,
                payment_due_day=5,
            )

    def test_credit_card_requires_either_account_id_or_name(self) -> None:
        with pytest.raises(ValidationError):
            CreditCardCreate(
                last_four_digits="4321",
                credit_limit=Decimal("50000.00"),
                statement_day=10,
                payment_due_day=28,
            )
        with pytest.raises(ValidationError):
            CreditCardCreate(
                account_id=uuid.uuid4(),
                account_name="Duplicate Target",
                last_four_digits="4321",
                credit_limit=Decimal("50000.00"),
                statement_day=10,
                payment_due_day=28,
            )

    def test_transaction_rejects_non_positive_amount_and_normalizes_currency(self) -> None:
        with pytest.raises(ValidationError):
            TransactionCreate(
                account_id=uuid.uuid4(),
                direction=TransactionDirection.DEBIT,
                kind=TransactionKind.EXPENSE,
                amount=Decimal("0.00"),
                occurred_at=datetime.now(UTC),
                payment_method=PaymentMethod.UPI,
            )

        tx = TransactionCreate(
            account_id=uuid.uuid4(),
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("450.50"),
            currency="inr",
            occurred_at=datetime.now(UTC),
            payment_method=PaymentMethod.UPI,
        )
        assert tx.currency == "INR"


class _DummySession:
    async def flush(self) -> None:
        return None


class _FakeSummaryAccountRepo:
    def __init__(self, accounts: list[FinancialAccount]) -> None:
        self._accounts = accounts

    async def sum_balances_by_type(
        self,
        user_id: uuid.UUID,
        *,
        active_only: bool = True,
    ) -> dict[AccountType, Decimal]:
        totals: dict[AccountType, Decimal] = {}
        for acc in self._accounts:
            if acc.user_id != user_id or (active_only and not acc.is_active):
                continue
            totals[acc.account_type] = totals.get(acc.account_type, Decimal("0.00")) + (
                acc.current_balance
            )
        return totals

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        account_type: AccountType | None = None,
        active_only: bool = True,
        include_card: bool = False,
    ) -> list[FinancialAccount]:
        _ = include_card
        return [
            acc
            for acc in self._accounts
            if acc.user_id == user_id
            and (account_type is None or acc.account_type == account_type)
            and (not active_only or acc.is_active)
        ]


class _FakeSummaryCardRepo:
    def __init__(self, cards: list[CreditCard]) -> None:
        self._cards = cards

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        active_only: bool = True,
        include_account: bool = True,
    ) -> list[CreditCard]:
        _ = include_account
        return [
            card
            for card in self._cards
            if card.user_id == user_id and (not active_only or card.is_active)
        ]


@pytest.mark.asyncio
async def test_balance_summary_keeps_liquid_assets_separate_from_card_debt() -> None:
    user_id = uuid.uuid4()
    user = User(id=user_id, email="summary@example.com", full_name="Summary User", is_active=True)
    now = datetime.now(UTC)

    bank_acc = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user_id,
        name="HDFC Savings",
        account_type=AccountType.BANK,
        currency="INR",
        current_balance=Decimal("85000.00"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    cash_acc = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user_id,
        name="Cash Wallet",
        account_type=AccountType.CASH,
        currency="INR",
        current_balance=Decimal("3200.00"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    card_acc = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user_id,
        name="ICICI Amazon Pay",
        account_type=AccountType.CREDIT_CARD,
        currency="INR",
        current_balance=Decimal("18500.00"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    card = CreditCard(
        id=uuid.uuid4(),
        user_id=user_id,
        account_id=card_acc.id,
        card_network=CardNetwork.VISA,
        last_four_digits="9876",
        credit_limit=Decimal("150000.00"),
        statement_day=12,
        payment_due_day=2,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    card.account = card_acc

    service = AccountService(_DummySession())  # type: ignore[arg-type]
    fake_acc_repo: Any = _FakeSummaryAccountRepo([bank_acc, cash_acc, card_acc])
    fake_card_repo: Any = _FakeSummaryCardRepo([card])
    service.account_repo = fake_acc_repo
    service.card_repo = fake_card_repo

    summary = await service.get_balance_summary(user)
    assert summary.liquid_assets_by_type == {
        "bank": Decimal("85000.00"),
        "cash": Decimal("3200.00"),
        "wallet": Decimal("0.00"),
    }
    assert summary.total_liquid_assets == Decimal("88200.00")
    assert summary.credit_card_outstanding == Decimal("18500.00")
    assert summary.total_credit_limit == Decimal("150000.00")
    assert summary.total_available_credit == Decimal("131500.00")
    assert summary.net_position == Decimal("69700.00")
    assert summary.active_account_count == 3
