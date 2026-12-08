"""API tests for Phase 3 accounts, credit cards, transactions, and sources."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.accounts import get_account_service
from app.api.v1.endpoints.credit_cards import get_credit_card_service
from app.api.v1.endpoints.transactions import get_transaction_service
from app.main import app
from app.models.credit_card import CreditCard
from app.models.financial_account import AccountType, FinancialAccount
from app.models.raw_financial_record import (
    EmailClassification,
    RawFinancialRecord,
    RawSourceType,
    RecordProcessingStatus,
)
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.models.user import User
from app.schemas.transaction import TransactionCreate
from app.services.account_service import AccountService
from app.services.credit_card_service import CreditCardService
from app.services.transaction_service import TransactionService


class _FakeSession:
    def __init__(self) -> None:
        self.commit_count = 0

    async def commit(self) -> None:
        self.commit_count += 1

    async def flush(self) -> None:
        return None


class _FakeLedgerStore:
    """In-memory backing store shared across fake Phase 3 repositories."""

    def __init__(self) -> None:
        self.accounts: dict[uuid.UUID, FinancialAccount] = {}
        self.cards: dict[uuid.UUID, CreditCard] = {}
        self.transactions: dict[uuid.UUID, Transaction] = {}
        self.sources: dict[uuid.UUID, TransactionSource] = {}
        self.raw_records: dict[uuid.UUID, RawFinancialRecord] = {}


def _stamp_entity(entity: Any) -> Any:
    now = datetime.now(UTC)
    if getattr(entity, "id", None) is None:
        entity.id = uuid.uuid4()
    if getattr(entity, "created_at", None) is None:
        entity.created_at = now
    entity.updated_at = now
    return entity


def _make_extracted_gmail_record(user_id: uuid.UUID) -> RawFinancialRecord:
    now = datetime.now(UTC)
    return RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=user_id,
        source_type=RawSourceType.GMAIL,
        source_record_id=f"gmail-{uuid.uuid4()}",
        sender="alerts@example.com",
        subject="INR 450 spent at Swiggy",
        received_at=now,
        raw_content="INR 450 debited via UPI to Swiggy",
        content_hash=uuid.uuid4().hex,
        is_redacted=True,
        classification=EmailClassification.UPI_ALERT,
        extracted_payload={
            "amount": "450.00",
            "currency": "INR",
            "direction": "debit",
            "kind": "expense",
            "occurred_at": now.isoformat(),
            "merchant_name": "Swiggy",
            "payment_method": "upi",
            "account_hint": "1234",
            "reference_number": "UPI123456",
            "confidence": 0.9,
        },
        processing_status=RecordProcessingStatus.EXTRACTED,
        retry_count=0,
        created_at=now,
        updated_at=now,
    )


class _FakeAccountRepo:
    def __init__(self, store: _FakeLedgerStore) -> None:
        self.store = store

    async def add(self, account: FinancialAccount) -> FinancialAccount:
        _stamp_entity(account)
        account.credit_card = self._find_card(account.id)
        self.store.accounts[account.id] = account
        return account

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

    def _find_card(self, account_id: uuid.UUID) -> CreditCard | None:
        for card in self.store.cards.values():
            if card.account_id == account_id:
                return card
        return None

    async def get_by_id_for_user(
        self,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_card: bool = False,
    ) -> FinancialAccount | None:
        acc = self.store.accounts.get(account_id)
        if acc is None or acc.user_id != user_id:
            return None
        if include_card:
            acc.credit_card = self._find_card(acc.id)
        return acc

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        account_type: AccountType | None = None,
        active_only: bool = True,
        include_card: bool = False,
    ) -> list[FinancialAccount]:
        results: list[FinancialAccount] = []
        for acc in self.store.accounts.values():
            if acc.user_id != user_id:
                continue
            if account_type is not None and acc.account_type != account_type:
                continue
            if active_only and not acc.is_active:
                continue
            if include_card:
                acc.credit_card = self._find_card(acc.id)
            results.append(acc)
        return results

    async def sum_balances_by_type(
        self,
        user_id: uuid.UUID,
        *,
        active_only: bool = True,
    ) -> dict[AccountType, Decimal]:
        totals: dict[AccountType, Decimal] = {}
        for acc in self.store.accounts.values():
            if acc.user_id != user_id or (active_only and not acc.is_active):
                continue
            totals[acc.account_type] = totals.get(acc.account_type, Decimal("0.00")) + (
                acc.current_balance
            )
        return totals


class _FakeCardRepo:
    def __init__(self, store: _FakeLedgerStore) -> None:
        self.store = store

    async def add(self, card: CreditCard) -> CreditCard:
        _stamp_entity(card)
        acc = self.store.accounts.get(card.account_id)
        if acc is not None:
            card.account = acc
            acc.credit_card = card
        self.store.cards[card.id] = card
        return card

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

    async def get_by_id_for_user(
        self,
        card_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_account: bool = True,
    ) -> CreditCard | None:
        card = self.store.cards.get(card_id)
        if card is None or card.user_id != user_id:
            return None
        if include_account:
            card.account = self.store.accounts.get(card.account_id)  # type: ignore[assignment]
        return card

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        active_only: bool = True,
        include_account: bool = True,
    ) -> list[CreditCard]:
        results: list[CreditCard] = []
        for card in self.store.cards.values():
            if card.user_id != user_id or (active_only and not card.is_active):
                continue
            if include_account:
                card.account = self.store.accounts.get(card.account_id)  # type: ignore[assignment]
            results.append(card)
        return results

    async def sum_cycle_activity(
        self,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        cycle_start: datetime,
        cycle_end: datetime,
    ) -> tuple[Decimal, Decimal]:
        debits = Decimal("0.00")
        credits = Decimal("0.00")
        for tx in self.store.transactions.values():
            if (
                tx.account_id == account_id
                and tx.user_id == user_id
                and cycle_start <= tx.occurred_at <= cycle_end
            ):
                if tx.direction == TransactionDirection.DEBIT:
                    debits += tx.amount
                else:
                    credits += tx.amount
        return debits, credits


class _FakeTransactionRepo:
    def __init__(self, store: _FakeLedgerStore) -> None:
        self.store = store

    async def add(self, tx: Transaction) -> Transaction:
        _stamp_entity(tx)
        self.store.transactions[tx.id] = tx
        return tx

    async def delete(self, tx: Transaction) -> None:
        self.store.transactions.pop(tx.id, None)
        for src_id in [s.id for s in self.store.sources.values() if s.transaction_id == tx.id]:
            self.store.sources.pop(src_id, None)

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

    async def get_by_id_for_user(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_sources: bool = True,
        include_account: bool = True,
    ) -> Transaction | None:
        tx = self.store.transactions.get(transaction_id)
        if tx is None or tx.user_id != user_id:
            return None
        if include_account:
            tx.account = self.store.accounts.get(tx.account_id)  # type: ignore[assignment]
        if include_sources:
            tx.sources = [s for s in self.store.sources.values() if s.transaction_id == tx.id]
        return tx

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        kind: TransactionKind | None = None,
        direction: TransactionDirection | None = None,
        category: str | None = None,
        status: TransactionStatus | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Transaction], int]:
        rows: list[Transaction] = []
        for tx in self.store.transactions.values():
            if tx.user_id != user_id:
                continue
            if account_id is not None and tx.account_id != account_id:
                continue
            if kind is not None and tx.kind != kind:
                continue
            if direction is not None and tx.direction != direction:
                continue
            if category is not None and tx.category != category:
                continue
            if status is not None and tx.status != status:
                continue
            if start_at is not None and tx.occurred_at < start_at:
                continue
            if end_at is not None and tx.occurred_at > end_at:
                continue
            tx.account = self.store.accounts.get(tx.account_id)  # type: ignore[assignment]
            tx.sources = [s for s in self.store.sources.values() if s.transaction_id == tx.id]
            rows.append(tx)
        rows.sort(key=lambda item: item.occurred_at, reverse=True)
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
    def __init__(self, store: _FakeLedgerStore) -> None:
        self.store = store

    async def add(self, source: TransactionSource) -> TransactionSource:
        _stamp_entity(source)
        self.store.sources[source.id] = source
        return source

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


class _FakeRawRecordRepo:
    def __init__(self, store: _FakeLedgerStore) -> None:
        self.store = store

    async def get_by_id_for_user(
        self,
        record_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_attachments: bool = True,
    ) -> RawFinancialRecord | None:
        _ = include_attachments
        rec = self.store.raw_records.get(record_id)
        if rec is None or rec.user_id != user_id:
            return None
        return rec

    async def list_with_extracted_payload(
        self,
        user_id: uuid.UUID,
        *,
        limit: int = 500,
    ) -> list[RawFinancialRecord]:
        rows = [
            rec
            for rec in self.store.raw_records.values()
            if rec.user_id == user_id and rec.extracted_payload is not None
        ]
        rows.sort(key=lambda rec: rec.received_at, reverse=True)
        return rows[:limit]

    async def list_pending_for_stage(
        self,
        user_id: uuid.UUID,
        *,
        processing_status: RecordProcessingStatus,
        connection_id: uuid.UUID | None = None,
        limit: int = 100,
    ) -> list[RawFinancialRecord]:
        _ = connection_id
        rows = [
            rec
            for rec in self.store.raw_records.values()
            if rec.user_id == user_id and rec.processing_status == processing_status
        ]
        rows.sort(key=lambda rec: rec.received_at)
        return rows[:limit]


def _build_services(store: _FakeLedgerStore) -> tuple[
    AccountService,
    CreditCardService,
    TransactionService,
    _FakeSession,
]:
    fake_session = _FakeSession()
    session: Any = fake_session
    acc_repo: Any = _FakeAccountRepo(store)
    card_repo: Any = _FakeCardRepo(store)
    tx_repo: Any = _FakeTransactionRepo(store)
    src_repo: Any = _FakeSourceRepo(store)
    raw_repo: Any = _FakeRawRecordRepo(store)

    account_svc = AccountService(session)
    account_svc.account_repo = acc_repo
    account_svc.card_repo = card_repo
    account_svc.raw_record_repo = raw_repo

    card_svc = CreditCardService(session)
    card_svc.card_repo = card_repo
    card_svc.account_repo = acc_repo

    tx_svc = TransactionService(session)
    tx_svc.tx_repo = tx_repo
    tx_svc.source_repo = src_repo
    tx_svc.account_repo = acc_repo
    tx_svc.raw_record_repo = raw_repo

    return account_svc, card_svc, tx_svc, fake_session


@pytest.mark.asyncio
async def test_accounts_credit_cards_and_transactions_api_flow() -> None:
    user = User(
        id=uuid.uuid4(),
        email="ledger-api@example.com",
        full_name="Ledger User",
        is_active=True,
    )
    store = _FakeLedgerStore()
    account_svc, card_svc, tx_svc, _ = _build_services(store)

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_account_service] = lambda: account_svc
    app.dependency_overrides[get_credit_card_service] = lambda: card_svc
    app.dependency_overrides[get_transaction_service] = lambda: tx_svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # 1. Create liquid accounts
            bank_resp = await client.post(
                "/api/v1/accounts",
                json={
                    "name": "HDFC Salary",
                    "account_type": "bank",
                    "institution": "HDFC Bank",
                    "current_balance": "120000.00",
                },
            )
            assert bank_resp.status_code == 201
            bank_id = bank_resp.json()["id"]

            cash_resp = await client.post(
                "/api/v1/accounts",
                json={
                    "name": "Cash On Hand",
                    "account_type": "cash",
                    "current_balance": "5000.00",
                },
            )
            assert cash_resp.status_code == 201

            # 2. Cannot link CreditCard to a bank account
            bad_card_resp = await client.post(
                "/api/v1/credit-cards",
                json={
                    "account_id": bank_id,
                    "card_network": "visa",
                    "last_four_digits": "1111",
                    "credit_limit": "50000.00",
                    "statement_day": 15,
                    "payment_due_day": 5,
                },
            )
            assert bad_card_resp.status_code == 422

            # 3. Create CreditCard with auto-provisioned credit_card account
            card_resp = await client.post(
                "/api/v1/credit-cards",
                json={
                    "account_name": "HDFC Regalia Gold",
                    "institution": "HDFC Bank",
                    "current_balance": "25000.00",
                    "card_network": "mastercard",
                    "last_four_digits": "4422",
                    "credit_limit": "200000.00",
                    "statement_day": 15,
                    "payment_due_day": 5,
                    "grace_period_days": 3,
                },
            )
            assert card_resp.status_code == 201
            card_data = card_resp.json()
            card_id = card_data["id"]
            card_account_id = card_data["account_id"]

            # Duplicate card on same account returns 409
            dup_card_resp = await client.post(
                "/api/v1/credit-cards",
                json={
                    "account_id": card_account_id,
                    "card_network": "visa",
                    "last_four_digits": "9999",
                    "credit_limit": "50000.00",
                    "statement_day": 15,
                    "payment_due_day": 5,
                },
            )
            assert dup_card_resp.status_code == 409

            # 4. Summary keeps liquid assets strictly separate from card liabilities
            summary_resp = await client.get("/api/v1/accounts/summary")
            assert summary_resp.status_code == 200
            summary = summary_resp.json()
            assert summary["total_liquid_assets"] == "125000.00"
            assert summary["credit_card_outstanding"] == "25000.00"
            assert summary["total_credit_limit"] == "200000.00"
            assert summary["total_available_credit"] == "175000.00"
            assert summary["net_position"] == "100000.00"

            # 5. Record transactions on the card inside March 2026 billing cycle
            tx1_resp = await client.post(
                "/api/v1/transactions",
                json={
                    "account_id": card_account_id,
                    "direction": "debit",
                    "kind": "expense",
                    "amount": "1200.00",
                    "occurred_at": "2026-03-08T14:30:00Z",
                    "merchant_name": "Swiggy",
                    "description": "Dinner order",
                    "category": "Food",
                    "payment_method": "credit_card",
                    "source": {
                        "source_type": "gmail_email",
                        "external_ref": "gmail:msg-swiggy-1",
                        "confidence": "0.950",
                    },
                },
            )
            assert tx1_resp.status_code == 201
            tx1_body = tx1_resp.json()
            assert tx1_body["created"] is True
            tx1_id = tx1_body["transaction"]["id"]
            assert len(tx1_body["transaction"]["sources"]) == 1

            # Idempotent replay of same external_ref returns existing transaction
            replay_resp = await client.post(
                "/api/v1/transactions",
                json={
                    "account_id": card_account_id,
                    "direction": "debit",
                    "kind": "expense",
                    "amount": "1200.00",
                    "occurred_at": "2026-03-08T14:30:00Z",
                    "payment_method": "credit_card",
                    "source": {
                        "source_type": "gmail_email",
                        "external_ref": "gmail:msg-swiggy-1",
                    },
                },
            )
            assert replay_resp.status_code == 201
            assert replay_resp.json()["created"] is False
            assert replay_resp.json()["transaction"]["id"] == tx1_id

            # Attach a statement-line provenance source to the same transaction
            attach_resp = await client.post(
                f"/api/v1/transactions/{tx1_id}/sources",
                json={
                    "source_type": "card_statement_line",
                    "external_ref": "stmt:2026-03:line-12",
                    "reference_number": "UTR998877",
                },
            )
            assert attach_resp.status_code == 201

            # Refund inside same cycle
            refund_resp = await client.post(
                "/api/v1/transactions",
                json={
                    "account_id": card_account_id,
                    "direction": "credit",
                    "kind": "refund",
                    "amount": "200.00",
                    "occurred_at": "2026-03-09T10:00:00Z",
                    "merchant_name": "Swiggy",
                    "description": "Partial refund",
                    "payment_method": "credit_card",
                },
            )
            assert refund_resp.status_code == 201

            # Near-duplicate transaction surfaces potential_duplicate_ids
            dup_hint_resp = await client.post(
                "/api/v1/transactions",
                json={
                    "account_id": card_account_id,
                    "direction": "debit",
                    "kind": "expense",
                    "amount": "1200.00",
                    "occurred_at": "2026-03-08T18:00:00Z",
                    "payment_method": "credit_card",
                },
            )
            assert dup_hint_resp.status_code == 201
            assert tx1_id in dup_hint_resp.json()["potential_duplicate_ids"]

            # 6. Credit card cycle summary
            cycle_resp = await client.get(
                f"/api/v1/credit-cards/{card_id}/cycle?as_of=2026-03-10"
            )
            assert cycle_resp.status_code == 200
            cycle = cycle_resp.json()
            assert cycle["cycle_debits"] == "2400.00"
            assert cycle["cycle_credits"] == "200.00"
            assert cycle["net_cycle_spend"] == "2200.00"
            assert cycle["next_statement_date"] == "2026-03-15"
            assert cycle["next_due_date"] == "2026-04-05"
            assert cycle["utilization_percent"] == "12.50"

            # 7. Filter and fetch single transaction with 2 sources
            tx_get = await client.get(f"/api/v1/transactions/{tx1_id}")
            assert tx_get.status_code == 200
            assert len(tx_get.json()["sources"]) == 2

            # Update & delete second transaction
            dup_tx_id = dup_hint_resp.json()["transaction"]["id"]
            patch_resp = await client.patch(
                f"/api/v1/transactions/{dup_tx_id}",
                json={"notes": "Duplicate check confirmed separate order"},
            )
            assert patch_resp.status_code == 200
            assert patch_resp.json()["notes"] == "Duplicate check confirmed separate order"

            del_resp = await client.delete(f"/api/v1/transactions/{dup_tx_id}")
            assert del_resp.status_code == 204
    finally:
        app.dependency_overrides.clear()


@pytest.mark.api
async def test_promote_extracted_gmail_record_creates_linked_transaction_idempotently() -> None:
    now = datetime.now(UTC)
    user = User(
        id=uuid.uuid4(),
        email="promotion@example.com",
        full_name="Promotion User",
        default_currency="INR",
        timezone="Asia/Kolkata",
        is_active=True,
    )
    store = _FakeLedgerStore()
    account = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user.id,
        name="Everyday Bank",
        account_type=AccountType.BANK,
        currency="INR",
        current_balance=Decimal("1000.00"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    record = _make_extracted_gmail_record(user.id)
    store.accounts[account.id] = account
    store.raw_records[record.id] = record
    _, _, tx_service, fake_session = _build_services(store)
    commits_before = fake_session.commit_count

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_transaction_service] = lambda: tx_service
    payload = {
        "account_id": str(account.id),
        "amount": "450.00",
        "direction": "debit",
        "kind": "expense",
        "payment_method": "upi",
    }

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                f"/api/v1/transactions/from-raw-record/{record.id}",
                json=payload,
            )
            assert response.status_code == 201
            body = response.json()
            transaction_id = body["transaction"]["id"]
            assert body["created"] is True
            assert body["transaction"]["amount"] == "450.00"
            assert body["transaction"]["merchant_name"] == "Swiggy"
            assert body["transaction"]["sources"][0]["raw_financial_record_id"] == str(record.id)
            assert record.processing_status == RecordProcessingStatus.LINKED
            assert fake_session.commit_count == commits_before + 1

            replay = await client.post(
                f"/api/v1/transactions/from-raw-record/{record.id}",
                json=payload,
            )
            assert replay.status_code == 201
            assert replay.json()["created"] is False
            assert replay.json()["transaction"]["id"] == transaction_id
            assert len(store.transactions) == 1
            assert fake_session.commit_count == commits_before + 1
    finally:
        app.dependency_overrides.clear()


@pytest.mark.api
async def test_promote_extracted_gmail_record_requires_duplicate_confirmation() -> None:
    now = datetime.now(UTC)
    user = User(
        id=uuid.uuid4(),
        email="promotion-duplicate@example.com",
        full_name="Promotion Duplicate",
        default_currency="INR",
        timezone="Asia/Kolkata",
        is_active=True,
    )
    store = _FakeLedgerStore()
    account = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user.id,
        name="Everyday Bank",
        account_type=AccountType.BANK,
        currency="INR",
        current_balance=Decimal("1000.00"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    record = _make_extracted_gmail_record(user.id)
    store.accounts[account.id] = account
    store.raw_records[record.id] = record
    _, _, tx_service, fake_session = _build_services(store)
    existing = await tx_service.create_transaction(
        user,
        TransactionCreate(
            account_id=account.id,
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("450.00"),
            currency="INR",
            occurred_at=record.received_at,
            payment_method=PaymentMethod.UPI,
        ),
    )
    existing_id = existing.transaction.id

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_transaction_service] = lambda: tx_service
    payload = {
        "account_id": str(account.id),
        "amount": "450.00",
        "direction": "debit",
        "kind": "expense",
        "payment_method": "upi",
    }
    commits_before = fake_session.commit_count

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                f"/api/v1/transactions/from-raw-record/{record.id}",
                json=payload,
            )
            assert response.status_code == 409
            assert str(existing_id) in response.json()["error"]["details"][
                "potential_duplicate_ids"
            ]
            assert len(store.transactions) == 1
            assert record.processing_status == RecordProcessingStatus.EXTRACTED
            assert fake_session.commit_count == commits_before

            confirmed = await client.post(
                f"/api/v1/transactions/from-raw-record/{record.id}",
                json={**payload, "confirm_potential_duplicates": True},
            )
            assert confirmed.status_code == 201
            assert confirmed.json()["created"] is True
            assert str(existing_id) in confirmed.json()["potential_duplicate_ids"]
            assert len(store.transactions) == 2
            assert fake_session.commit_count == commits_before + 1
    finally:
        app.dependency_overrides.clear()



@pytest.mark.api
async def test_discover_account_hints_from_extracted_records() -> None:
    """Verify GET /accounts/discovered-hints groups email hints and tracks linked status."""
    now = datetime.now(UTC)
    store = _FakeLedgerStore()
    account_svc, card_svc, _, _ = _build_services(store)
    user = User(
        id=uuid.uuid4(),
        email="discover@example.com",
        full_name="Discover User",
        default_currency="INR",
        timezone="Asia/Kolkata",
        is_active=True,
        created_at=now,
        updated_at=now,
    )

    rec1 = RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="msg-hdfc-1",
        sender="alerts@hdfcbank.net",
        sender_email="alerts@hdfcbank.net",
        subject="INR 500 debited from A/c XX1234",
        received_at=now,
        content_hash="h1" * 32,
        classification=EmailClassification.UPI_ALERT,
        processing_status=RecordProcessingStatus.EXTRACTED,
        extracted_payload={
            "account_hint": "1234",
            "payment_method": "upi",
            "currency": "INR",
            "available_balance": "42500.50",
        },
        created_at=now,
        updated_at=now,
    )
    rec2 = RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="msg-icici-1",
        sender="credit_cards@icicibank.com",
        sender_email="credit_cards@icicibank.com",
        subject="Transaction alert on ICICI Credit Card XX9876",
        received_at=now - timedelta(hours=1),
        content_hash="h2" * 32,
        classification=EmailClassification.CARD_ALERT,
        processing_status=RecordProcessingStatus.EXTRACTED,
        extracted_payload={
            "account_hint": "9876",
            "payment_method": "credit_card",
            "currency": "INR",
        },
        created_at=now,
        updated_at=now,
    )
    store.raw_records[rec1.id] = rec1
    store.raw_records[rec2.id] = rec2

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_account_service] = lambda: account_svc
    app.dependency_overrides[get_credit_card_service] = lambda: card_svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/api/v1/accounts/discovered-hints")
            assert resp.status_code == 200
            data = resp.json()
            assert data["total"] == 2
            assert data["unlinked_count"] == 2
            by_digits = {item["account_hint"]: item for item in data["items"]}
            assert by_digits["1234"]["suggested_account_type"] == "bank"
            assert by_digits["1234"]["suggested_institution"] == "HDFC Bank"
            assert Decimal(
                str(by_digits["1234"]["latest_available_balance"])
            ) == Decimal("42500.50")
            assert by_digits["9876"]["suggested_account_type"] == "credit_card"
            assert by_digits["9876"]["suggested_institution"] == "ICICI Bank"

            # Create card ending in 9876 and confirm discovery updates already_linked
            create_card = await client.post(
                "/api/v1/credit-cards",
                json={
                    "account_name": "ICICI Amazon Pay",
                    "institution": "ICICI Bank",
                    "card_network": "visa",
                    "last_four_digits": "9876",
                    "credit_limit": "100000.00",
                    "statement_day": 15,
                    "payment_due_day": 5,
                },
            )
            assert create_card.status_code == 201

            resp_after = await client.get("/api/v1/accounts/discovered-hints")
            assert resp_after.status_code == 200
            after = resp_after.json()
            assert after["unlinked_count"] == 1
            by_digits_after = {item["account_hint"]: item for item in after["items"]}
            assert by_digits_after["9876"]["already_linked"] is True
            assert by_digits_after["1234"]["already_linked"] is False
    finally:
        app.dependency_overrides.clear()



@pytest.mark.api
async def test_promote_extracted_records_batch_matches_hints_and_flags_ambiguous() -> None:
    """Verify POST /transactions/promote-batch matches account hints and queues unmatched."""
    now = datetime.now(UTC)
    store = _FakeLedgerStore()
    account_svc, card_svc, tx_service, _ = _build_services(store)
    user = User(
        id=uuid.uuid4(),
        email="batch-promote@example.com",
        full_name="Batch Promote",
        default_currency="INR",
        timezone="Asia/Kolkata",
        is_active=True,
        created_at=now,
        updated_at=now,
    )

    from app.models.credit_card import CardNetwork
    from app.schemas.account import FinancialAccountCreate
    from app.schemas.credit_card import CreditCardCreate

    bank_acc = await account_svc.create_account(
        user,
        FinancialAccountCreate(
            name="HDFC Savings",
            account_type=AccountType.BANK,
            masked_number="XX1234",
            currency="INR",
            current_balance=Decimal("10000.00"),
        ),
    )
    card_res = await card_svc.create_credit_card(
        user,
        CreditCardCreate(
            account_name="ICICI Card",
            card_network=CardNetwork.VISA,
            last_four_digits="9876",
            credit_limit=Decimal("50000.00"),
            statement_day=15,
            payment_due_day=5,
        ),
    )

    r_bank = RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="gm-bank-1",
        sender="alerts@hdfcbank.net",
        subject="Rs 450 debited A/c XX1234 at Swiggy",
        received_at=now - timedelta(hours=3),
        content_hash="b1" * 32,
        classification=EmailClassification.UPI_ALERT,
        processing_status=RecordProcessingStatus.EXTRACTED,
        extracted_payload={
            "amount": "450.00",
            "direction": "debit",
            "kind": "expense",
            "payment_method": "upi",
            "account_hint": "1234",
            "merchant_name": "Swiggy",
        },
        created_at=now,
        updated_at=now,
    )
    r_card = RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="gm-card-1",
        sender="cards@icicibank.com",
        subject="INR 1200 spent on Card XX9876 at Amazon",
        received_at=now - timedelta(hours=2),
        content_hash="b2" * 32,
        classification=EmailClassification.CARD_ALERT,
        processing_status=RecordProcessingStatus.EXTRACTED,
        extracted_payload={
            "amount": "1200.00",
            "direction": "debit",
            "kind": "expense",
            "payment_method": "credit_card",
            "account_hint": "9876",
            "merchant_name": "Amazon",
        },
        created_at=now,
        updated_at=now,
    )
    r_unknown = RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="gm-unk-1",
        sender="alerts@axisbank.com",
        subject="INR 900 spent on Card XX5555",
        received_at=now - timedelta(hours=1),
        content_hash="b3" * 32,
        classification=EmailClassification.CARD_ALERT,
        processing_status=RecordProcessingStatus.EXTRACTED,
        extracted_payload={
            "amount": "900.00",
            "direction": "debit",
            "kind": "expense",
            "payment_method": "credit_card",
            "account_hint": "5555",
        },
        created_at=now,
        updated_at=now,
    )
    store.raw_records[r_bank.id] = r_bank
    store.raw_records[r_card.id] = r_card
    store.raw_records[r_unknown.id] = r_unknown

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_transaction_service] = lambda: tx_service

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/api/v1/transactions/promote-batch",
                json={"auto_categorize": False, "fallback_to_single_active_account": False},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["scanned"] == 3
            assert data["promoted"] == 2
            assert data["needs_account_review"] == 1
            promoted_accs = {tx["account_id"] for tx in data["transactions"]}
            assert promoted_accs == {str(bank_acc.id), str(card_res.account_id)}
            assert r_bank.processing_status == RecordProcessingStatus.LINKED
            assert r_card.processing_status == RecordProcessingStatus.LINKED
            assert r_unknown.processing_status == RecordProcessingStatus.EXTRACTED
            assert data["unmatched_records"][0]["account_hint"] == "5555"
            assert data["unmatched_records"][0]["reason"] == "unmatched_account_hint"
    finally:
        app.dependency_overrides.clear()
