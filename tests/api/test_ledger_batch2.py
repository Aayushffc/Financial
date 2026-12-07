"""API tests for Batch 2 statements, transfers, card settlements, and transaction matching."""

import base64
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.statements import get_statement_service
from app.api.v1.endpoints.transaction_matches import get_transaction_match_service
from app.api.v1.endpoints.transfers import get_transfer_service
from app.main import app
from app.models.financial_account import AccountType, FinancialAccount
from app.models.ingestion_job import IngestionJob
from app.models.raw_financial_record import RawFinancialRecord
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
from app.models.transfer import Transfer, TransferStatus, TransferType
from app.models.user import User
from app.services.statement_service import StatementService
from app.services.transaction_match_service import TransactionMatchService
from app.services.transfer_service import TransferService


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


class _Batch2Store:
    def __init__(self) -> None:
        self.accounts: dict[uuid.UUID, FinancialAccount] = {}
        self.transactions: dict[uuid.UUID, Transaction] = {}
        self.sources: dict[uuid.UUID, TransactionSource] = {}
        self.statements: dict[uuid.UUID, Statement] = {}
        self.transfers: dict[uuid.UUID, Transfer] = {}
        self.matches: dict[uuid.UUID, TransactionMatch] = {}
        self.raw_records: dict[uuid.UUID, RawFinancialRecord] = {}
        self.jobs: dict[uuid.UUID, IngestionJob] = {}


class _FakeAccountRepo:
    def __init__(self, store: _Batch2Store) -> None:
        self.store = store

    async def get_by_id_for_user(
        self,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_card: bool = False,
    ) -> FinancialAccount | None:
        _ = include_card
        acc = self.store.accounts.get(account_id)
        return acc if acc is not None and acc.user_id == user_id else None

    async def flush(self) -> None:
        return None


class _FakeJobRepo:
    def __init__(self, store: _Batch2Store) -> None:
        self.store = store

    async def get_by_id_for_user(
        self,
        job_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> IngestionJob | None:
        job = self.store.jobs.get(job_id)
        return job if job is not None and job.user_id == user_id else None


class _FakeRawRepo:
    def __init__(self, store: _Batch2Store) -> None:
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
        return rec if rec is not None and rec.user_id == user_id else None


class _FakeStatementRepo:
    def __init__(self, store: _Batch2Store) -> None:
        self.store = store

    async def add(self, statement: Statement) -> Statement:
        _stamp(statement)
        self.store.statements[statement.id] = statement
        return statement

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

    async def get_by_id_for_user(
        self,
        statement_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_account: bool = True,
    ) -> Statement | None:
        st = self.store.statements.get(statement_id)
        if st is None or st.user_id != user_id:
            return None
        if include_account:
            st.account = self.store.accounts.get(st.account_id)  # type: ignore[assignment]
        return st

    async def get_by_user_file_hash(
        self,
        user_id: uuid.UUID,
        file_hash: str,
    ) -> Statement | None:
        for st in self.store.statements.values():
            if st.user_id == user_id and st.file_hash == file_hash:
                st.account = self.store.accounts.get(st.account_id)  # type: ignore[assignment]
                return st
        return None

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        statement_type: StatementType | None = None,
        processing_status: StatementProcessingStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Statement], int]:
        rows: list[Statement] = []
        for st in self.store.statements.values():
            if st.user_id != user_id:
                continue
            if account_id is not None and st.account_id != account_id:
                continue
            if statement_type is not None and st.statement_type != statement_type:
                continue
            if processing_status is not None and st.processing_status != processing_status:
                continue
            st.account = self.store.accounts.get(st.account_id)  # type: ignore[assignment]
            rows.append(st)
        return rows[offset : offset + limit], len(rows)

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
            if tx is None or tx.user_id != user_id:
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


class _FakeTxRepo:
    def __init__(self, store: _Batch2Store) -> None:
        self.store = store

    async def add(self, tx: Transaction) -> Transaction:
        _stamp(tx)
        self.store.transactions[tx.id] = tx
        return tx

    async def delete(self, tx: Transaction) -> None:
        self.store.transactions.pop(tx.id, None)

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
    def __init__(self, store: _Batch2Store) -> None:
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


class _FakeTransferRepo:
    def __init__(self, store: _Batch2Store) -> None:
        self.store = store

    async def add(self, transfer: Transfer) -> Transfer:
        _stamp(transfer)
        self.store.transfers[transfer.id] = transfer
        return transfer

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

    async def get_by_id_for_user(
        self,
        transfer_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_details: bool = True,
    ) -> Transfer | None:
        tr = self.store.transfers.get(transfer_id)
        if tr is None or tr.user_id != user_id:
            return None
        if include_details:
            tr.from_account = self.store.accounts.get(tr.from_account_id)  # type: ignore[assignment]
            tr.to_account = self.store.accounts.get(tr.to_account_id)  # type: ignore[assignment]
        return tr

    async def get_by_linked_transaction(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> Transfer | None:
        for tr in self.store.transfers.values():
            if tr.user_id == user_id and transaction_id in (
                tr.outgoing_transaction_id,
                tr.incoming_transaction_id,
                tr.reversal_outgoing_transaction_id,
                tr.reversal_incoming_transaction_id,
            ):
                return tr
        return None

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        transfer_type: TransferType | None = None,
        status: TransferStatus | None = None,
        account_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Transfer], int]:
        rows: list[Transfer] = []
        for tr in self.store.transfers.values():
            if tr.user_id != user_id:
                continue
            if transfer_type is not None and tr.transfer_type != transfer_type:
                continue
            if status is not None and tr.status != status:
                continue
            if account_id is not None and account_id not in (tr.from_account_id, tr.to_account_id):
                continue
            tr.from_account = self.store.accounts.get(tr.from_account_id)  # type: ignore[assignment]
            tr.to_account = self.store.accounts.get(tr.to_account_id)  # type: ignore[assignment]
            rows.append(tr)
        return rows[offset : offset + limit], len(rows)


class _FakeMatchRepo:
    def __init__(self, store: _Batch2Store) -> None:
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
        _ = include_transactions
        m = self.store.matches.get(match_id)
        return m if m is not None and m.user_id == user_id else None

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
        rows = [
            m
            for m in self.store.matches.values()
            if m.user_id == user_id
            and (status is None or m.status == status)
            and (transaction_id is None or m.transaction_id == transaction_id)
            and (statement_id is None or m.statement_id == statement_id)
        ]
        return rows[offset : offset + limit], len(rows)


def _wire_services(store: _Batch2Store) -> tuple[
    StatementService,
    TransferService,
    TransactionMatchService,
]:
    session: Any = _FakeSession()
    acc_repo: Any = _FakeAccountRepo(store)
    tx_repo: Any = _FakeTxRepo(store)
    src_repo: Any = _FakeSourceRepo(store)
    stmt_repo: Any = _FakeStatementRepo(store)
    job_repo: Any = _FakeJobRepo(store)
    raw_repo: Any = _FakeRawRepo(store)
    transfer_repo: Any = _FakeTransferRepo(store)
    match_repo: Any = _FakeMatchRepo(store)

    stmt_svc = StatementService(session)
    stmt_svc.statement_repo = stmt_repo
    stmt_svc.account_repo = acc_repo
    stmt_svc.job_repo = job_repo

    transfer_svc = TransferService(session)
    transfer_svc.transfer_repo = transfer_repo
    transfer_svc.account_repo = acc_repo
    transfer_svc.tx_repo = tx_repo
    transfer_svc.source_repo = src_repo

    match_svc = TransactionMatchService(session)
    match_svc.match_repo = match_repo
    match_svc.tx_repo = tx_repo
    match_svc.source_repo = src_repo
    match_svc.raw_record_repo = raw_repo
    match_svc.statement_repo = stmt_repo

    return stmt_svc, transfer_svc, match_svc


@pytest.mark.asyncio
async def test_batch2_statements_transfers_and_matching_api_scenarios() -> None:
    user_a = User(id=uuid.uuid4(), email="a@example.com", full_name="User A", is_active=True)
    user_b = User(id=uuid.uuid4(), email="b@example.com", full_name="User B", is_active=True)
    active_user: dict[str, User] = {"current": user_a}

    store = _Batch2Store()
    now = datetime.now(UTC)
    savings = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user_a.id,
        name="HDFC Savings",
        account_type=AccountType.BANK,
        currency="INR",
        current_balance=Decimal("50000.00"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    secondary_bank = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user_a.id,
        name="ICICI Savings",
        account_type=AccountType.BANK,
        currency="INR",
        current_balance=Decimal("10000.00"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    card_acc = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user_a.id,
        name="HDFC Card",
        account_type=AccountType.CREDIT_CARD,
        currency="INR",
        current_balance=Decimal("15000.00"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    user_b_bank = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user_b.id,
        name="User B Bank",
        account_type=AccountType.BANK,
        currency="INR",
        current_balance=Decimal("9000.00"),
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    for acc in (savings, secondary_bank, card_acc, user_b_bank):
        store.accounts[acc.id] = acc

    stmt_svc, transfer_svc, match_svc = _wire_services(store)
    app.dependency_overrides[get_current_user] = lambda: active_user["current"]
    app.dependency_overrides[get_statement_service] = lambda: stmt_svc
    app.dependency_overrides[get_transfer_service] = lambda: transfer_svc
    app.dependency_overrides[get_transaction_match_service] = lambda: match_svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # Scenario 1: Upload the same statement twice -> duplicate detected
            encoded_pdf = base64.b64encode(b"%PDF-1.4 statement march 2026").decode("ascii")
            upload_1 = await client.post(
                "/api/v1/statements/upload",
                json={
                    "account_id": str(savings.id),
                    "statement_type": "bank",
                    "file_name": "hdfc-mar-2026.pdf",
                    "content_base64": encoded_pdf,
                    "statement_period_start": "2026-03-01",
                    "statement_period_end": "2026-03-31",
                    "opening_balance": "40000.00",
                    "closing_balance": "40000.00",
                },
            )
            assert upload_1.status_code == 201
            assert upload_1.json()["duplicate_detected"] is False
            stmt_id = upload_1.json()["statement"]["id"]

            upload_2 = await client.post(
                "/api/v1/statements/upload",
                json={
                    "account_id": str(savings.id),
                    "statement_type": "bank",
                    "file_name": "hdfc-mar-2026-copy.pdf",
                    "content_base64": encoded_pdf,
                },
            )
            assert upload_2.status_code == 201
            assert upload_2.json()["duplicate_detected"] is True
            assert upload_2.json()["statement"]["id"] == stmt_id

            # Scenario 2: Statement belongs to another user -> rejected
            active_user["current"] = user_b
            other_get = await client.get(f"/api/v1/statements/{stmt_id}")
            assert other_get.status_code == 404
            other_reconcile = await client.get(f"/api/v1/statements/{stmt_id}/reconcile")
            assert other_reconcile.status_code == 404
            active_user["current"] = user_a

            # Scenario 3: Transfer between two owned accounts -> no income or expense generated
            tr_resp = await client.post(
                "/api/v1/transfers",
                json={
                    "from_account_id": str(savings.id),
                    "to_account_id": str(secondary_bank.id),
                    "amount": "10000.00",
                    "occurred_at": "2026-03-10T10:00:00Z",
                    "notes": "Move to secondary",
                },
            )
            assert tr_resp.status_code == 201
            tr_data = tr_resp.json()
            assert savings.current_balance == Decimal("40000.00")
            assert secondary_bank.current_balance == Decimal("20000.00")
            out_leg = store.transactions[uuid.UUID(tr_data["outgoing_transaction_id"])]
            in_leg = store.transactions[uuid.UUID(tr_data["incoming_transaction_id"])]
            assert out_leg.kind == TransactionKind.TRANSFER
            assert in_leg.kind == TransactionKind.TRANSFER

            # Reconcile March bank statement after transfer debit
            reconcile_resp = await client.get(f"/api/v1/statements/{stmt_id}/reconcile")
            assert reconcile_resp.status_code == 200
            assert reconcile_resp.json()["ledger_debits"] == "10000.00"
            assert reconcile_resp.json()["ledger_computed_closing"] == "30000.00"

            # Scenario 9: Reverse the transfer -> original history preserved & balances restored
            rev_resp = await client.post(
                f"/api/v1/transfers/{tr_data['id']}/reverse",
                json={"notes": "Entered wrong destination"},
            )
            assert rev_resp.status_code == 200
            rev_data = rev_resp.json()
            assert rev_data["status"] == "reversed"
            assert savings.current_balance == Decimal("50000.00")
            assert secondary_bank.current_balance == Decimal("10000.00")
            # Original legs still exist untouched alongside the two new reversal legs
            assert uuid.UUID(tr_data["outgoing_transaction_id"]) in store.transactions
            assert uuid.UUID(tr_data["incoming_transaction_id"]) in store.transactions
            assert uuid.UUID(rev_data["reversal_outgoing_transaction_id"]) in store.transactions
            assert uuid.UUID(rev_data["reversal_incoming_transaction_id"]) in store.transactions

            # Scenario 4: Credit card bill settlement -> liability reduced, no duplicate expense
            cc_pay_resp = await client.post(
                "/api/v1/transfers",
                json={
                    "from_account_id": str(savings.id),
                    "to_account_id": str(card_acc.id),
                    "amount": "10000.00",
                    "occurred_at": "2026-03-12T12:00:00Z",
                },
            )
            assert cc_pay_resp.status_code == 201
            assert cc_pay_resp.json()["transfer_type"] == "card_bill_payment"
            assert savings.current_balance == Decimal("40000.00")
            assert card_acc.current_balance == Decimal("5000.00")
            assert (
                store.transactions[
                    uuid.UUID(cc_pay_resp.json()["outgoing_transaction_id"])
                ].kind
                == TransactionKind.CARD_PAYMENT
            )

            # Scenario 5: Transfer amount mismatch -> rejected (422)
            leg_out = _stamp(
                Transaction(
                    id=uuid.uuid4(),
                    user_id=user_a.id,
                    account_id=savings.id,
                    direction=TransactionDirection.DEBIT,
                    kind=TransactionKind.EXPENSE,
                    amount=Decimal("2500.00"),
                    currency="INR",
                    occurred_at=now,
                    payment_method=PaymentMethod.BANK_TRANSFER,
                    status=TransactionStatus.POSTED,
                )
            )
            leg_in = _stamp(
                Transaction(
                    id=uuid.uuid4(),
                    user_id=user_a.id,
                    account_id=secondary_bank.id,
                    direction=TransactionDirection.CREDIT,
                    kind=TransactionKind.INCOME,
                    amount=Decimal("2400.00"),
                    currency="INR",
                    occurred_at=now,
                    payment_method=PaymentMethod.BANK_TRANSFER,
                    status=TransactionStatus.POSTED,
                )
            )
            store.transactions[leg_out.id] = leg_out
            store.transactions[leg_in.id] = leg_in

            mismatch_resp = await client.post(
                "/api/v1/transfers",
                json={
                    "from_account_id": str(savings.id),
                    "to_account_id": str(secondary_bank.id),
                    "amount": "2500.00",
                    "occurred_at": now.isoformat(),
                    "outgoing_transaction_id": str(leg_out.id),
                    "incoming_transaction_id": str(leg_in.id),
                },
            )
            assert mismatch_resp.status_code == 422

            # Scenario 6: Same transaction found in Gmail and statement -> One canonical transaction
            amazon_tx = _stamp(
                Transaction(
                    id=uuid.uuid4(),
                    user_id=user_a.id,
                    account_id=savings.id,
                    direction=TransactionDirection.DEBIT,
                    kind=TransactionKind.EXPENSE,
                    amount=Decimal("1500.00"),
                    currency="INR",
                    occurred_at=datetime(2026, 3, 15, 11, 0, tzinfo=UTC),
                    merchant_name="Amazon",
                    description="Order #123",
                    payment_method=PaymentMethod.UPI,
                    status=TransactionStatus.POSTED,
                )
            )
            store.transactions[amazon_tx.id] = amazon_tx
            store.sources[uuid.uuid4()] = _stamp(
                TransactionSource(
                    id=uuid.uuid4(),
                    user_id=user_a.id,
                    transaction_id=amazon_tx.id,
                    source_type=TransactionSourceType.GMAIL_EMAIL,
                    external_ref="gmail:amz-1500",
                    is_primary=True,
                )
            )

            eval_same = await client.post(
                "/api/v1/transaction-matches/evaluate",
                json={
                    "account_id": str(savings.id),
                    "amount": "1500.00",
                    "occurred_at": "2026-03-15T11:30:00Z",
                    "merchant_name": "AMAZON INDIA",
                    "source_type": "bank_statement_line",
                    "external_ref": "stmt:line-amz-1500",
                    "statement_id": stmt_id,
                },
            )
            assert eval_same.status_code == 200
            eval_same_data = eval_same.json()
            assert eval_same_data["outcome"] == "auto_confirmed"
            assert eval_same_data["canonical_transaction_id"] == str(amazon_tx.id)
            amazon_sources = [
                s for s in store.sources.values() if s.transaction_id == amazon_tx.id
            ]
            assert len(amazon_sources) == 2

            # Scenario 7: Same amount but different merchants -> Not automatically matched
            eval_diff = await client.post(
                "/api/v1/transaction-matches/evaluate",
                json={
                    "account_id": str(savings.id),
                    "amount": "1500.00",
                    "occurred_at": "2026-03-15T12:00:00Z",
                    "merchant_name": "Flipkart",
                    "source_type": "bank_statement_line",
                    "external_ref": "stmt:line-fk-1500",
                    "statement_id": stmt_id,
                },
            )
            assert eval_diff.status_code == 200
            assert eval_diff.json()["outcome"] == "no_match"
            assert eval_diff.json()["attached_source_id"] is None
    finally:
        app.dependency_overrides.clear()
