"""API tests for Phase 4 Batch 5 recurring transaction detection and cashflow forecasting."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.recurring import get_scheduled_spend_service
from app.main import app
from app.models.financial_account import AccountType, FinancialAccount
from app.models.scheduled_spend import RecurrenceFrequency, RecurringPatternKind, ScheduledSpend
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.user import User
from app.services.scheduled_spend_service import ScheduledSpendService


class _FakeSession:
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None


def _stamp(entity: Any) -> Any:
    now = datetime.now(UTC)
    if getattr(entity, "id", None) is None:
        entity.id = uuid.uuid4()
    if getattr(entity, "created_at", None) is None:
        entity.created_at = now
    entity.updated_at = now
    return entity


class _RecurringStore:
    def __init__(self) -> None:
        self.accounts: dict[uuid.UUID, FinancialAccount] = {}
        self.transactions: dict[uuid.UUID, Transaction] = {}
        self.rules: dict[uuid.UUID, ScheduledSpend] = {}


class _FakeScheduledRepo:
    def __init__(self, store: _RecurringStore) -> None:
        self.store = store

    async def add(self, rule: ScheduledSpend) -> ScheduledSpend:
        _stamp(rule)
        self.store.rules[rule.id] = rule
        return rule

    async def delete(self, rule: ScheduledSpend) -> None:
        self.store.rules.pop(rule.id, None)

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

    async def get_by_id_for_user(
        self,
        rule_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> ScheduledSpend | None:
        r = self.store.rules.get(rule_id)
        return r if r is not None and r.user_id == user_id else None

    async def get_by_pattern_key(
        self,
        user_id: uuid.UUID,
        pattern_key: str,
    ) -> ScheduledSpend | None:
        for r in self.store.rules.values():
            if r.user_id == user_id and r.pattern_key == pattern_key:
                return r
        return None

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        pattern_kind: RecurringPatternKind | None = None,
        frequency: RecurrenceFrequency | None = None,
        active_only: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[ScheduledSpend], int]:
        rows = [
            r
            for r in self.store.rules.values()
            if r.user_id == user_id
            and (not active_only or r.is_active)
            and (pattern_kind is None or r.pattern_kind == pattern_kind)
            and (frequency is None or r.frequency == frequency)
        ]
        rows.sort(key=lambda item: (item.next_due_date, item.name))
        return rows[offset : offset + limit], len(rows)


class _FakeTxRepo:
    def __init__(self, store: _RecurringStore) -> None:
        self.store = store

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        limit: int = 100,
        offset: int = 0,
        **kwargs: Any,
    ) -> tuple[list[Transaction], int]:
        _ = kwargs
        rows = [
            t
            for t in self.store.transactions.values()
            if t.user_id == user_id and (account_id is None or t.account_id == account_id)
        ]
        return rows[offset : offset + limit], len(rows)


class _FakeAccountRepo:
    def __init__(self, store: _RecurringStore) -> None:
        self.store = store

    async def get_by_id_for_user(
        self,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_card: bool = False,
    ) -> FinancialAccount | None:
        _ = include_card
        a = self.store.accounts.get(account_id)
        return a if a is not None and a.user_id == user_id else None


@pytest.mark.asyncio
async def test_recurring_detection_and_forecast_api_flow() -> None:
    user = User(id=uuid.uuid4(), email="rec@example.com", full_name="Rec User", is_active=True)
    store = _RecurringStore()
    acc = _stamp(
        FinancialAccount(
            id=uuid.uuid4(),
            user_id=user.id,
            name="HDFC Salary",
            account_type=AccountType.BANK,
            currency="INR",
            current_balance=Decimal("100000.00"),
            is_active=True,
        )
    )
    store.accounts[acc.id] = acc

    def _add_tx(
        *,
        dt: datetime,
        amount: str,
        direction: TransactionDirection,
        kind: TransactionKind,
        merchant_name: str | None,
        description: str,
        category: str,
        payment_method: PaymentMethod = PaymentMethod.BANK_TRANSFER,
    ) -> None:
        tx = _stamp(
            Transaction(
                id=uuid.uuid4(),
                user_id=user.id,
                account_id=acc.id,
                direction=direction,
                kind=kind,
                amount=Decimal(amount),
                currency="INR",
                occurred_at=dt,
                merchant_name=merchant_name,
                description=description,
                category=category,
                payment_method=payment_method,
                status=TransactionStatus.POSTED,
            )
        )
        store.transactions[tx.id] = tx

    # 1. Netflix subscription (monthly on 5th)
    for month in (1, 2, 3):
        _add_tx(
            dt=datetime(2026, month, 5, 10, 0, tzinfo=UTC),
            amount="649.00",
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            merchant_name="Netflix",
            description="Netflix subscription",
            category="Entertainment",
            payment_method=PaymentMethod.CREDIT_CARD,
        )

    # 2. Monthly House Rent (dated descriptions without merchant)
    for month, label in ((1, "Jan"), (2, "Feb"), (3, "Mar")):
        _add_tx(
            dt=datetime(2026, month, 2, 9, 0, tzinfo=UTC),
            amount="22000.00",
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            merchant_name=None,
            description=f"House Rent {label} 2026",
            category="Rent and utilities",
        )

    # 3. Monthly Salary deposit (last day of month)
    for dt_val in (
        datetime(2026, 1, 31, 12, 0, tzinfo=UTC),
        datetime(2026, 2, 28, 12, 0, tzinfo=UTC),
        datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
    ):
        _add_tx(
            dt=dt_val,
            amount="95000.00",
            direction=TransactionDirection.CREDIT,
            kind=TransactionKind.INCOME,
            merchant_name="Acme Corp",
            description="Monthly Salary Credit",
            category="Salary and income",
        )

    # 4. Auto-debit Bike EMI (monthly on 10th)
    for month in (1, 2, 3):
        _add_tx(
            dt=datetime(2026, month, 10, 8, 0, tzinfo=UTC),
            amount="6200.00",
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            merchant_name="Bajaj Finance",
            description="Bike Loan EMI Auto Debit",
            category="Shopping",
            payment_method=PaymentMethod.AUTO_DEBIT,
        )

    # 5. Variable Utility bill (electricity)
    for month, amt in ((1, "1250.00"), (2, "1490.00"), (3, "1180.00")):
        _add_tx(
            dt=datetime(2026, month, 15, 11, 0, tzinfo=UTC),
            amount=amt,
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            merchant_name="BESCOM",
            description="Electricity Bill",
            category="Rent and utilities",
        )

    # 6. Internal transfer (should NOT become recurring expense)
    for month in (1, 2, 3):
        _add_tx(
            dt=datetime(2026, month, 12, 11, 0, tzinfo=UTC),
            amount="10000.00",
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.TRANSFER,
            merchant_name="ICICI Savings",
            description="Self transfer",
            category="Transfers",
        )

    svc = ScheduledSpendService(_FakeSession())  # type: ignore[arg-type]
    fake_sched: Any = _FakeScheduledRepo(store)
    fake_tx: Any = _FakeTxRepo(store)
    fake_acc: Any = _FakeAccountRepo(store)
    svc.scheduled_repo = fake_sched
    svc.tx_repo = fake_tx
    svc.account_repo = fake_acc

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_scheduled_spend_service] = lambda: svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # 1. Detect recurring patterns on April 1, 2026
            detect_resp = await client.post(
                "/api/v1/recurring/detect",
                json={"as_of": "2026-04-01", "persist": True},
            )
            assert detect_resp.status_code == 200
            detect_data = detect_resp.json()
            assert detect_data["patterns_detected"] == 5
            assert detect_data["created_rules"] == 5

            by_kind = {p["pattern_kind"]: p for p in detect_data["patterns"]}
            assert set(by_kind.keys()) == {"subscription", "rent", "salary", "emi", "utility"}
            assert by_kind["subscription"]["name"] == "Netflix"
            assert by_kind["salary"]["direction"] == "credit"
            assert by_kind["emi"]["auto_pay"] is True
            assert by_kind["utility"]["expected_amount"] == "1250.00"

            # Re-running detect updates existing rules idempotently (0 new rules)
            re_detect = await client.post(
                "/api/v1/recurring/detect",
                json={"as_of": "2026-04-01", "persist": True},
            )
            assert re_detect.status_code == 200
            assert re_detect.json()["created_rules"] == 0
            assert re_detect.json()["updated_rules"] == 5

            # 2. Forecast April 2026 upcoming transactions (30-day window from Apr 1 -> May 1)
            forecast_resp = await client.get(
                "/api/v1/recurring/forecast?horizon_days=30&as_of=2026-04-01"
            )
            assert forecast_resp.status_code == 200
            fc = forecast_resp.json()
            assert fc["total_expected_inflows"] == "95000.00"
            assert Decimal(fc["total_expected_outflows"]) == Decimal("30099.00")
            assert Decimal(fc["net_projected_cashflow"]) == Decimal("64901.00")

            # 3. Manual rule create, patch, and delete
            manual_resp = await client.post(
                "/api/v1/recurring",
                json={
                    "name": "Gym Membership",
                    "pattern_kind": "subscription",
                    "direction": "debit",
                    "category": "Healthcare",
                    "expected_amount": "1500.00",
                    "frequency": "monthly",
                    "next_due_date": "2026-04-20",
                },
            )
            assert manual_resp.status_code == 201
            rule_id = manual_resp.json()["id"]

            patch_resp = await client.patch(
                f"/api/v1/recurring/{rule_id}",
                json={"expected_amount": "1650.00"},
            )
            assert patch_resp.status_code == 200
            assert patch_resp.json()["expected_amount"] == "1650.00"

            del_resp = await client.delete(f"/api/v1/recurring/{rule_id}")
            assert del_resp.status_code == 204
    finally:
        app.dependency_overrides.clear()
