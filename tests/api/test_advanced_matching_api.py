"""API tests for Phase 4 Batch 4 refund matching, duplicates, pending-to-settled, and review."""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.statements import get_match_service_for_statement
from app.api.v1.endpoints.transaction_matches import get_transaction_match_service
from app.main import app
from app.models.financial_account import AccountType, FinancialAccount
from app.models.statement import Statement, StatementProcessingStatus, StatementType
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_match import MatchStatus, TransactionMatch
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.models.user import User
from app.services.transaction_match_service import TransactionMatchService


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


class _AdvMatchStore:
    def __init__(self) -> None:
        self.accounts: dict[uuid.UUID, FinancialAccount] = {}
        self.transactions: dict[uuid.UUID, Transaction] = {}
        self.sources: dict[uuid.UUID, TransactionSource] = {}
        self.statements: dict[uuid.UUID, Statement] = {}
        self.matches: dict[uuid.UUID, TransactionMatch] = {}


class _FakeTxRepo:
    def __init__(self, store: _AdvMatchStore) -> None:
        self.store = store

    async def add(self, tx: Transaction) -> Transaction:
        _stamp(tx)
        self.store.transactions[tx.id] = tx
        return tx

    async def delete(self, tx: Transaction) -> None:
        self.store.transactions.pop(tx.id, None)

    async def delete_by_id_direct(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> None:
        tx = self.store.transactions.get(transaction_id)
        if tx is not None and tx.user_id == user_id:
            self.store.transactions.pop(transaction_id, None)

    async def flush(self) -> None:
        return None

    async def get_by_id_for_user(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_sources: bool = True,
        include_account: bool = True,
    ) -> Transaction | None:
        _ = include_sources, include_account
        tx = self.store.transactions.get(transaction_id)
        return tx if tx is not None and tx.user_id == user_id else None

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        kind: TransactionKind | None = None,
        direction: TransactionDirection | None = None,
        status: TransactionStatus | None = None,
        limit: int = 50,
        offset: int = 0,
        **kwargs: Any,
    ) -> tuple[list[Transaction], int]:
        _ = kwargs
        rows = [
            tx
            for tx in self.store.transactions.values()
            if tx.user_id == user_id
            and (account_id is None or tx.account_id == account_id)
            and (kind is None or tx.kind == kind)
            and (direction is None or tx.direction == direction)
            and (status is None or tx.status == status)
        ]
        return rows[offset : offset + limit], len(rows)

    async def find_duplicate_candidates(
        self,
        user_id: uuid.UUID,
        *,
        amount: Decimal,
        occurred_at: datetime,
        window_hours: int = 48,
        account_id: uuid.UUID | None = None,
    ) -> list[Transaction]:
        delta = timedelta(hours=window_hours)
        return [
            tx
            for tx in self.store.transactions.values()
            if tx.user_id == user_id
            and tx.amount == amount
            and (occurred_at - delta) <= tx.occurred_at <= (occurred_at + delta)
            and (account_id is None or tx.account_id == account_id)
        ]


class _FakeSourceRepo:
    def __init__(self, store: _AdvMatchStore) -> None:
        self.store = store

    async def add(self, src: TransactionSource) -> TransactionSource:
        _stamp(src)
        self.store.sources[src.id] = src
        return src

    async def flush(self) -> None:
        return None

    async def get_by_user_source_ref(
        self,
        user_id: uuid.UUID,
        *,
        source_type: TransactionSourceType,
        external_ref: str,
    ) -> TransactionSource | None:
        for src in self.store.sources.values():
            if (
                src.user_id == user_id
                and src.source_type == source_type
                and src.external_ref == external_ref
            ):
                return src
        return None

    async def list_by_transaction(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> list[TransactionSource]:
        return [
            src
            for src in self.store.sources.values()
            if src.transaction_id == transaction_id and src.user_id == user_id
        ]

    async def reparent_sources(
        self,
        user_id: uuid.UUID,
        *,
        from_transaction_id: uuid.UUID,
        to_transaction_id: uuid.UUID,
    ) -> None:
        for src in self.store.sources.values():
            if src.user_id == user_id and src.transaction_id == from_transaction_id:
                src.transaction_id = to_transaction_id
                src.is_primary = False


class _FakeStatementRepo:
    def __init__(self, store: _AdvMatchStore) -> None:
        self.store = store

    async def get_by_id_for_user(
        self,
        statement_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_account: bool = True,
    ) -> Statement | None:
        _ = include_account
        st = self.store.statements.get(statement_id)
        return st if st is not None and st.user_id == user_id else None

    async def sum_statement_linked_transactions(
        self,
        statement_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> tuple[Decimal, Decimal, int]:
        tx_ids = {
            src.transaction_id
            for src in self.store.sources.values()
            if src.user_id == user_id and src.statement_id == statement_id
        }
        debits = Decimal("0.00")
        credits = Decimal("0.00")
        count = 0
        for tx_id in tx_ids:
            tx = self.store.transactions.get(tx_id)
            if tx is None:
                continue
            count += 1
            if tx.direction == TransactionDirection.DEBIT:
                debits += tx.amount
            else:
                credits += tx.amount
        return debits, credits, count

    async def sum_account_period_transactions(
        self,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        period_start: date,
        period_end: date,
    ) -> tuple[Decimal, Decimal, int]:
        start_dt = datetime.combine(period_start, time.min, tzinfo=UTC)
        end_dt = datetime.combine(period_end, time(23, 59, 59, 999999), tzinfo=UTC)
        debits = Decimal("0.00")
        credits = Decimal("0.00")
        count = 0
        for tx in self.store.transactions.values():
            if (
                tx.user_id == user_id
                and tx.account_id == account_id
                and start_dt <= tx.occurred_at <= end_dt
            ):
                count += 1
                if tx.direction == TransactionDirection.DEBIT:
                    debits += tx.amount
                else:
                    credits += tx.amount
        return debits, credits, count


class _FakeMatchRepo:
    def __init__(self, store: _AdvMatchStore) -> None:
        self.store = store

    async def add(self, match: TransactionMatch) -> TransactionMatch:
        _stamp(match)
        self.store.matches[match.id] = match
        return match

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

    async def get_by_id_for_user(
        self,
        match_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_transactions: bool = True,
    ) -> TransactionMatch | None:
        m = self.store.matches.get(match_id)
        if m is None or m.user_id != user_id:
            return None
        if include_transactions:
            m.transaction = self.store.transactions.get(m.transaction_id)  # type: ignore[assignment]
            m.matched_transaction = (
                self.store.transactions.get(m.matched_transaction_id)
                if m.matched_transaction_id
                else None
            )
        return m

    async def find_existing_for_source_ref(
        self,
        user_id: uuid.UUID,
        *,
        transaction_id: uuid.UUID,
        source_type: TransactionSourceType,
        external_ref: str,
    ) -> TransactionMatch | None:
        for m in self.store.matches.values():
            if (
                m.user_id == user_id
                and m.transaction_id == transaction_id
                and m.source_type == source_type
                and m.external_ref == external_ref
            ):
                return m
        return None

    async def exists_transaction_pair(
        self,
        user_id: uuid.UUID,
        tx_a_id: uuid.UUID,
        tx_b_id: uuid.UUID,
    ) -> TransactionMatch | None:
        for m in self.store.matches.values():
            if m.user_id != user_id:
                continue
            if {m.transaction_id, m.matched_transaction_id} == {tx_a_id, tx_b_id}:
                return m
        return None

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        status: MatchStatus | None = None,
        transaction_id: uuid.UUID | None = None,
        statement_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TransactionMatch], int]:
        rows: list[TransactionMatch] = []
        for m in self.store.matches.values():
            if m.user_id != user_id:
                continue
            if status is not None and m.status != status:
                continue
            if transaction_id is not None and m.transaction_id != transaction_id:
                continue
            if statement_id is not None and m.statement_id != statement_id:
                continue
            m.transaction = self.store.transactions.get(m.transaction_id)  # type: ignore[assignment]
            m.matched_transaction = (
                self.store.transactions.get(m.matched_transaction_id)
                if m.matched_transaction_id
                else None
            )
            rows.append(m)
        return rows[offset : offset + limit], len(rows)


def _wire_service(store: _AdvMatchStore) -> TransactionMatchService:
    session: Any = _FakeSession()
    svc = TransactionMatchService(session)
    fake_tx: Any = _FakeTxRepo(store)
    fake_src: Any = _FakeSourceRepo(store)
    fake_stmt: Any = _FakeStatementRepo(store)
    fake_match: Any = _FakeMatchRepo(store)
    svc.tx_repo = fake_tx
    svc.source_repo = fake_src
    svc.statement_repo = fake_stmt
    svc.match_repo = fake_match
    return svc


@pytest.mark.asyncio
async def test_advanced_matching_and_reconciliation_api_flows() -> None:
    user = User(id=uuid.uuid4(), email="adv@example.com", full_name="Adv User", is_active=True)
    store = _AdvMatchStore()
    now = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)

    acc = _stamp(
        FinancialAccount(
            id=uuid.uuid4(),
            user_id=user.id,
            name="HDFC Savings",
            account_type=AccountType.BANK,
            currency="INR",
            current_balance=Decimal("50000.00"),
            is_active=True,
        )
    )
    store.accounts[acc.id] = acc

    stmt = _stamp(
        Statement(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=acc.id,
            statement_type=StatementType.BANK,
            file_name="hdfc-mar.pdf",
            file_hash="a" * 64,
            statement_period_start=date(2026, 3, 1),
            statement_period_end=date(2026, 3, 31),
            opening_balance=Decimal("50000.00"),
            closing_balance=Decimal("49500.00"),
            processing_status=StatementProcessingStatus.UPLOADED,
        )
    )
    store.statements[stmt.id] = stmt

    # 1. Refund matching setup: full purchase + full refund, plus partial refund
    amz_buy = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=acc.id,
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("2000.00"),
            currency="INR",
            occurred_at=datetime(2026, 3, 1, 10, 0, tzinfo=UTC),
            merchant_name="Amazon",
            description="Shoes",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.POSTED,
        )
    )
    amz_refund = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=acc.id,
            direction=TransactionDirection.CREDIT,
            kind=TransactionKind.REFUND,
            amount=Decimal("2000.00"),
            currency="INR",
            occurred_at=datetime(2026, 3, 4, 15, 0, tzinfo=UTC),
            merchant_name="AMAZON INDIA",
            description="Return refund",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.POSTED,
        )
    )
    myntra_buy = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=acc.id,
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("3000.00"),
            currency="INR",
            occurred_at=datetime(2026, 3, 2, 12, 0, tzinfo=UTC),
            merchant_name="Myntra",
            description="Apparel",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.POSTED,
        )
    )
    myntra_partial_refund = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=acc.id,
            direction=TransactionDirection.CREDIT,
            kind=TransactionKind.REFUND,
            amount=Decimal("1000.00"),
            currency="INR",
            occurred_at=datetime(2026, 3, 5, 12, 0, tzinfo=UTC),
            merchant_name="Myntra",
            description="Partial item return",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.POSTED,
        )
    )

    # 2. Cross-source duplicate pair (Gmail vs Manual)
    uber_gmail = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=acc.id,
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("500.00"),
            currency="INR",
            occurred_at=now,
            merchant_name="Uber",
            description="Airport ride",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.POSTED,
        )
    )
    uber_manual = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=acc.id,
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("500.00"),
            currency="INR",
            occurred_at=now + timedelta(hours=2),
            merchant_name="Uber India",
            description="Manual cab note",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.POSTED,
        )
    )

    # 3. Pending manual entry + settled posted transaction
    swiggy_pending = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=acc.id,
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("450.00"),
            currency="INR",
            occurred_at=datetime(2026, 3, 18, 20, 0, tzinfo=UTC),
            merchant_name="Swiggy",
            description="Dinner NL entry",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.PENDING,
        )
    )
    swiggy_posted = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=acc.id,
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("450.00"),
            currency="INR",
            occurred_at=datetime(2026, 3, 19, 10, 0, tzinfo=UTC),
            merchant_name="Swiggy",
            description="Swiggy settled debit",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.POSTED,
        )
    )

    for tx in (
        amz_buy,
        amz_refund,
        myntra_buy,
        myntra_partial_refund,
        uber_gmail,
        uber_manual,
        swiggy_pending,
        swiggy_posted,
    ):
        store.transactions[tx.id] = tx

    store.sources[uuid.uuid4()] = _stamp(
        TransactionSource(
            id=uuid.uuid4(),
            user_id=user.id,
            transaction_id=uber_gmail.id,
            source_type=TransactionSourceType.GMAIL_EMAIL,
            external_ref="gmail:uber-500",
            is_primary=True,
        )
    )
    store.sources[uuid.uuid4()] = _stamp(
        TransactionSource(
            id=uuid.uuid4(),
            user_id=user.id,
            transaction_id=uber_manual.id,
            source_type=TransactionSourceType.MANUAL_NL,
            external_ref="nl:uber-500",
            is_primary=True,
        )
    )
    store.sources[uuid.uuid4()] = _stamp(
        TransactionSource(
            id=uuid.uuid4(),
            user_id=user.id,
            transaction_id=swiggy_pending.id,
            source_type=TransactionSourceType.MANUAL_NL,
            external_ref="nl:swiggy-450",
            is_primary=True,
        )
    )

    svc = _wire_service(store)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_transaction_match_service] = lambda: svc
    app.dependency_overrides[get_match_service_for_statement] = lambda: svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # 1. Refund matching: full auto-confirmed, partial goes to review queue
            refund_resp = await client.post(
                "/api/v1/transaction-matches/refunds/match",
                json={"lookback_days": 30, "auto_confirm": True},
            )
            assert refund_resp.status_code == 200
            refund_data = refund_resp.json()
            assert refund_data["auto_confirmed"] == 1
            assert refund_data["suggested"] == 1
            # Both purchase and refund stay in the ledger!
            assert amz_buy.id in store.transactions
            assert amz_refund.id in store.transactions
            assert amz_buy.status == TransactionStatus.RECONCILED

            # Confirm partial refund from human review queue -> keeps BOTH transactions!
            queue_resp = await client.get("/api/v1/transaction-matches/review-queue")
            assert queue_resp.status_code == 200
            partial_match_id = queue_resp.json()["items"][0]["match"]["id"]
            confirm_partial = await client.post(
                f"/api/v1/transaction-matches/{partial_match_id}/confirm",
                json={"reason": "Verified partial refund"},
            )
            assert confirm_partial.status_code == 200
            assert confirm_partial.json()["status"] == "confirmed"
            assert myntra_buy.id in store.transactions
            assert myntra_partial_refund.id in store.transactions

            # 2. Cross-source duplicate scan -> suggests Uber Gmail + Manual pair (not auto-merged)
            dup_resp = await client.post(
                "/api/v1/transaction-matches/duplicates/scan",
                json={"window_hours": 72, "auto_merge_high_confidence": False},
            )
            assert dup_resp.status_code == 200
            assert dup_resp.json()["suggested"] == 1

            # Human reviews queue & rejects (e.g., two separate rides same day) -> preserves both!
            queue_2 = await client.get("/api/v1/transaction-matches/review-queue")
            assert queue_2.json()["total"] == 1
            assert queue_2.json()["items"][0]["transaction"]["merchant_name"] == "Uber"
            dup_match_id = queue_2.json()["items"][0]["match"]["id"]
            reject_resp = await client.post(
                f"/api/v1/transaction-matches/{dup_match_id}/reject",
                json={"reason": "Took two separate Uber rides"},
            )
            assert reject_resp.status_code == 200
            assert reject_resp.json()["status"] == "rejected"
            assert uber_manual.id in store.transactions

            # 3. Pending-to-settled matching merges Swiggy pending onto settled tx
            pending_resp = await client.post(
                "/api/v1/transaction-matches/pending/match",
                json={"window_hours": 72, "auto_confirm_exact": True},
            )
            assert pending_resp.status_code == 200
            assert pending_resp.json()["auto_confirmed"] == 1
            assert swiggy_pending.id not in store.transactions
            assert swiggy_posted.status == TransactionStatus.RECONCILED
            posted_sources = [
                s for s in store.sources.values() if s.transaction_id == swiggy_posted.id
            ]
            assert len(posted_sources) == 1

            # 4. Batch statement line reconciliation: matches Uber + creates missing coffee entry
            reconcile_lines_resp = await client.post(
                f"/api/v1/statements/{stmt.id}/reconcile-lines",
                json={
                    "create_missing_transactions": True,
                    "lines": [
                        {
                            "external_ref": "stmt:line-uber-1",
                            "amount": "500.00",
                            "direction": "debit",
                            "occurred_at": now.isoformat(),
                            "merchant_name": "UBER",
                            "description": "Uber stmt line",
                        },
                        {
                            "external_ref": "stmt:line-missing-coffee",
                            "amount": "250.00",
                            "direction": "debit",
                            "occurred_at": "2026-03-20T09:00:00Z",
                            "merchant_name": "Blue Tokai",
                            "description": "Coffee",
                        },
                    ],
                },
            )
            assert reconcile_lines_resp.status_code == 200
            rl_data = reconcile_lines_resp.json()
            assert rl_data["matched_auto"] == 1
            assert rl_data["created_transactions"] == 1
            assert rl_data["balance_reconciliation"]["source_scope"] == "statement_linked"
    finally:
        app.dependency_overrides.clear()
