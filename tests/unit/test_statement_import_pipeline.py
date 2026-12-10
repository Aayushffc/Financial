"""Tests for generic CSV/PDF statement parsing, password unlock, account upsert & reconciliation."""

from __future__ import annotations

import base64
import io
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from pypdf import PdfWriter

from app.models.financial_account import AccountType, FinancialAccount
from app.models.ingestion_job import IngestionJob, IngestionJobStatus, IngestionJobType
from app.models.merchant import Merchant, MerchantAlias
from app.models.statement import Statement, StatementType
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_match import TransactionMatch
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.models.user import User
from app.schemas.statement import (
    StatementImportCommitLine,
    StatementImportCommitRequest,
    StatementImportPreviewRequest,
)
from app.services.statement_import_service import StatementImportService
from app.services.statement_parser_service import (
    _parse_amount_and_balance_from_block,
    _parse_pdf_rows_deterministic,
    extract_metadata_from_text,
    parse_csv_statement,
    parse_pdf_statement,
)


def _make_blank_pdf_bytes(*, password: str | None = None) -> bytes:
    """Create a minimal valid 1-page PDF (optionally AES/RC4 encrypted)."""
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=300)
    if password:
        writer.encrypt(password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.mark.unit
def test_csv_parser_detects_bank_metadata_banners_and_split_columns() -> None:
    """Generic CSV parser skips bank banners, infers metadata, and parses INR commas."""
    csv_body = "\n".join(
        [
            "Account Statement,01 Sep 2026 - 30 Nov 2026",
            "Customer Name,Aayush Soni",
            "Account No.,5848696392",
            "IFSC Code,KKBK0003547",
            "Currency,INDIAN RUPEE",
            "",
            "#,Date,Description,Chq/Ref. No.,Withdrawal (Dr.),Deposit (Cr.),Balance",
            '-,-,Opening Balance,-,-,-,"1,332.58"',
            '1,01 Sep 2026,UPI/Amazon Pay/RATN/624478304090/UPI,UPI-624400069470,60.99,,"1,271.59"',
            (
                '2,01 Sep 2026,UPI/AAYUSH SONI/ICIC/661013318332/UPI,'
                'UPI-624431736154,,"15,000.00","16,271.59"'
            ),
            '3,02 Sep 2026,UPI/ZEPTONOW/HDFC/173921272434/UPI,UPI-624407137602,298.00,,"15,973.59"',
        ]
    ).encode("utf-8")

    parsed = parse_csv_statement(csv_body, file_name="kotak_sep_nov.csv")
    assert parsed.file_format == "csv"
    assert parsed.metadata.institution == "Kotak Mahindra Bank"
    assert parsed.metadata.last_four_digits == "6392"
    assert parsed.metadata.masked_number == "XX6392"
    assert parsed.metadata.currency == "INR"
    assert parsed.metadata.opening_balance == Decimal("1332.58")
    assert parsed.metadata.statement_period_start == date(2026, 9, 1)
    assert parsed.metadata.statement_period_end == date(2026, 11, 30)
    assert len(parsed.lines) == 3

    assert parsed.lines[0].direction == TransactionDirection.DEBIT
    assert parsed.lines[0].amount == Decimal("60.99")
    assert parsed.lines[0].merchant_hint == "Amazon Pay"

    assert parsed.lines[1].direction == TransactionDirection.CREDIT
    assert parsed.lines[1].amount == Decimal("15000.00")

    assert parsed.lines[2].direction == TransactionDirection.DEBIT
    assert parsed.lines[2].amount == Decimal("298.00")
    assert parsed.metadata.total_debits == Decimal("358.99")
    assert parsed.metadata.total_credits == Decimal("15000.00")


@pytest.mark.unit
def test_csv_parser_handles_credit_card_single_amount_and_dr_cr_markers() -> None:
    """Credit card CSV with single Amount + Dr/Cr markers parses debits, refunds, and last-4."""
    cc_csv = "\n".join(
        [
            "ICICI Bank Credit Card Statement",
            "Card No: XXXX-4004",
            "Credit Limit: INR 1,50,000.00",
            "Total Amount Due: INR 1,750.00",
            "Payment Due Date: 22-12-2026",
            "Date,Transaction Details,Reference,Amount",
            "05-12-2026,SWIGGY BANGALORE,REF1001,450.00 Dr",
            "06-12-2026,AMAZON PAY CASHBACK,REF1002,200.00 Cr",
            "07-12-2026,UNIQLO INDIA,REF1003,1500.00 Dr",
        ]
    ).encode("utf-8")

    parsed = parse_csv_statement(cc_csv, file_name="icici_card.csv")
    assert parsed.metadata.statement_type == StatementType.CREDIT_CARD
    assert parsed.metadata.institution == "ICICI Bank"
    assert parsed.metadata.last_four_digits == "4004"
    assert parsed.metadata.credit_limit == Decimal("150000.00")
    assert parsed.metadata.closing_balance == Decimal("1750.00")
    assert parsed.metadata.due_date == date(2026, 12, 22)
    assert len(parsed.lines) == 3
    assert parsed.lines[0].direction == TransactionDirection.DEBIT
    assert parsed.lines[1].direction == TransactionDirection.CREDIT
    assert parsed.lines[2].direction == TransactionDirection.DEBIT


@pytest.mark.unit
async def test_encrypted_pdf_returns_password_required_and_invalid_password() -> None:
    """Password-protected PDFs prompt cleanly without raising 500 when locked or wrong password."""
    encrypted = _make_blank_pdf_bytes(password="SECRET123")

    missing = await parse_pdf_statement(encrypted, file_name="kotak_locked.pdf", password=None)
    assert missing.requires_password is True
    assert missing.is_password_protected is True
    assert missing.invalid_password is False

    wrong = await parse_pdf_statement(encrypted, file_name="kotak_locked.pdf", password="WRONG")
    assert wrong.requires_password is True
    assert wrong.is_password_protected is True
    assert wrong.invalid_password is True


@pytest.mark.unit
def test_kotak_multiline_pdf_rows_and_icici_running_balance_inference() -> None:
    """Deterministic PDF parser handles wrapped Kotak rows + ICICI no-opening-row math."""
    kotak_page_1 = "\n".join(
        [
            "Account Statement",
            "01 Sep 2026 - 30 Nov 2026",
            "Aayush Soni",
            "IFSC Code KKBK0003547",
            "Account No. 5848696392",
            "Account Type Savings",
            "Currency INDIAN RUPEE",
            "Savings Account Transactions",
            "# Date Description Chq/Ref. No. Withdrawal (Dr.) Deposit (Cr.) Balance",
            "- - Opening Balance - - - 1,332.58",
            "1 01 Sep 2026 UPI/Amazon",
            "Pay/RATN/624478304090/Request from",
            "UPI-624400069470 60.99 1,271.59",
            (
                "2 01 Sep 2026 UPI/AAYUSH SONI/ICIC/661013318332/UPI "
                "UPI-624431736154 15,000.00 16,271.59"
            ),
            "3 30 Sep 2026 Int.Pd:5848696392:01-07-2026 to 30-09-2026 26.00 16,297.59",
            "End of Statement",
            "Commonly Used Narrations",
            "UPI - Unified Payment Interface",
        ]
    )
    meta_k = extract_metadata_from_text(kotak_page_1, file_name="kotak.pdf")
    rows_k = _parse_pdf_rows_deterministic(
        [kotak_page_1], [kotak_page_1], file_hash="k" * 64, meta=meta_k
    )
    assert meta_k.institution == "Kotak Mahindra Bank"
    assert meta_k.last_four_digits == "6392"
    assert meta_k.opening_balance == Decimal("1332.58")
    assert len(rows_k) == 3
    assert [r.direction for r in rows_k] == [
        TransactionDirection.DEBIT,
        TransactionDirection.CREDIT,
        TransactionDirection.CREDIT,
    ]
    assert rows_k[0].amount == Decimal("60.99")
    assert rows_k[1].amount == Decimal("15000.00")
    assert rows_k[2].amount == Decimal("26.00")
    assert meta_k.closing_balance == Decimal("16297.59")

    # ICICI style: NO Opening Balance row printed, S No + DD.MM.YYYY, layout spacing
    icici_layout = "\n".join(
        [
            (
                "Statement of Transactions in Account no. 531701500331 in INR "
                "for the period September 9, 2026 - December 9, 2026"
            ),
            "Your Base Branch: ICICI BANK LIMITED",
            (
                "S No. Transaction Date  Cheque Number  Transaction Remarks         "
                "Withdrawal Amount (INR)   Deposit Amount (INR)   Balance (INR)"
            ),
            (
                "1     12.09.2026                       Sumit Pott UPI/Sumit/XX@ibl "
                "70.00                                              7842.29"
            ),
            (
                "2     12.09.2026                       Chhotu Lal UPI/Chhotu/XX@pty "
                "75.00                                             7767.29"
            ),
            (
                "3     01.10.2026                       Fund transfer INF/MECHLIN    "
                "                                41784.00           49551.29"
            ),
            (
                "4     04.10.2026                       CRED Club UPI/CRED/XXclub    "
                "13980.38                                          35570.91"
            ),
            "Legends for transactions in your Account Statement",
        ]
    )
    meta_i = extract_metadata_from_text(icici_layout, file_name="icici.pdf")
    rows_i = _parse_pdf_rows_deterministic(
        [icici_layout], [icici_layout], file_hash="i" * 64, meta=meta_i
    )
    assert meta_i.institution == "ICICI Bank"
    assert meta_i.last_four_digits == "0331"
    assert len(rows_i) == 4
    assert [r.direction for r in rows_i] == [
        TransactionDirection.DEBIT,
        TransactionDirection.DEBIT,
        TransactionDirection.CREDIT,
        TransactionDirection.DEBIT,
    ]
    assert meta_i.opening_balance == Decimal("7912.29")
    assert meta_i.closing_balance == Decimal("35570.91")


@pytest.mark.unit
def test_icici_pdf_issuer_detection_ignores_kotak_in_upi_narration() -> None:
    """Issuer cues still win when PDF extraction emits the statement header after its rows."""
    icici_text = "\n".join(
        [
            "Statement of Transactions in Account no. 531701500331 in INR",
            "S No. Transaction Date Transaction Remarks Withdrawal Deposit Balance",
            "1 12.09.2026",
            "Sumit Pott",
            "UPI/Sumit Pott/XX9352@ibl/UPI/AU SMALL FINANCE",
            "70.00 7842.29",
            "2 12.09.2026",
            "Chhotu Lal",
            "UPI/Chhotu Lal/XXv7zb@pty/UPI/YES BANK",
            "75.00 7767.29",
            "3 27.09.2026",
            "AAYUSH SON",
            "UPI/AAYUSH SON/XX16-1@okhdfcb/UPI/Kotak Mahi",
            "4000.00 11767.29",
            "Your Base Branch: ICICI BANK LIMITED, KOTA, RJ",
            "www.icici.bank.in",
        ]
    )
    meta = extract_metadata_from_text(icici_text, file_name="OpTransactionHistory.pdf")
    parsed_lines = _parse_pdf_rows_deterministic(
        [icici_text],
        [icici_text],
        file_hash="i" * 64,
        meta=meta,
    )

    assert meta.institution == "ICICI Bank"
    assert meta.last_four_digits == "0331"
    assert len(parsed_lines) == 3
    assert [line.direction for line in parsed_lines] == [
        TransactionDirection.DEBIT,
        TransactionDirection.DEBIT,
        TransactionDirection.CREDIT,
    ]
    assert meta.opening_balance == Decimal("7912.29")
    assert meta.closing_balance == Decimal("11767.29")


@pytest.mark.unit
def test_pdf_amount_parser_uses_plain_text_when_layout_has_no_amounts() -> None:
    """Wrapped PDF layout text must not hide amounts present in the plain extraction."""
    amount, direction, balance, _, _ = _parse_amount_and_balance_from_block(
        "UPI/Test merchant\n70.00 7842.29",
        "UPI/Test merchant",
        col_bounds=(None, None, None),
        prev_balance=None,
        statement_type=StatementType.BANK,
    )

    assert amount == Decimal("70.00")
    assert direction == TransactionDirection.DEBIT
    assert balance == Decimal("7842.29")


# ---------------------------------------------------------------------------
# In-memory Store for StatementImportService Preview -> Commit Reconciliation
# ---------------------------------------------------------------------------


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


class _ImportStore:
    def __init__(self, user: User) -> None:
        self.user = user
        self.accounts: dict[uuid.UUID, FinancialAccount] = {}
        self.cards: dict[uuid.UUID, Any] = {}
        self.statements: dict[uuid.UUID, Statement] = {}
        self.transactions: dict[uuid.UUID, Transaction] = {}
        self.sources: dict[uuid.UUID, TransactionSource] = {}
        self.matches: dict[uuid.UUID, TransactionMatch] = {}
        self.merchants: dict[uuid.UUID, Merchant] = {}
        self.aliases: dict[uuid.UUID, MerchantAlias] = {}


class _FakeAccountRepo:
    def __init__(self, store: _ImportStore) -> None:
        self.store = store

    async def list_by_user(self, user_id: uuid.UUID, **_kwargs: Any) -> list[FinancialAccount]:
        return [a for a in self.store.accounts.values() if a.user_id == user_id]

    async def get_by_id_for_user(
        self, account_id: uuid.UUID, user_id: uuid.UUID, **_kwargs: Any
    ) -> FinancialAccount | None:
        acc = self.store.accounts.get(account_id)
        return acc if acc and acc.user_id == user_id else None

    async def add(self, account: FinancialAccount) -> FinancialAccount:
        _stamp(account)
        if not hasattr(account, "credit_card"):
            account.credit_card = None
        self.store.accounts[account.id] = account
        return account


class _FakeCardRepo:
    def __init__(self, store: _ImportStore) -> None:
        self.store = store

    async def add(self, card: Any) -> Any:
        _stamp(card)
        self.store.cards[card.id] = card
        return card


class _FakeStatementRepo:
    def __init__(self, store: _ImportStore) -> None:
        self.store = store

    async def get_by_user_file_hash(self, user_id: uuid.UUID, file_hash: str) -> Statement | None:
        for st in self.store.statements.values():
            if st.user_id == user_id and st.file_hash == file_hash:
                return st
        return None

    async def get_by_id_for_user(
        self, statement_id: uuid.UUID, user_id: uuid.UUID, **_kwargs: Any
    ) -> Statement | None:
        st = self.store.statements.get(statement_id)
        if st and st.user_id == user_id:
            st.account = self.store.accounts.get(st.account_id)  # type: ignore[assignment]
            return st
        return None

    async def add(self, statement: Statement) -> Statement:
        _stamp(statement)
        statement.account = self.store.accounts.get(statement.account_id)  # type: ignore[assignment]
        self.store.statements[statement.id] = statement
        return statement


class _FakeTxRepo:
    def __init__(self, store: _ImportStore) -> None:
        self.store = store

    async def find_duplicate_candidates(
        self,
        user_id: uuid.UUID,
        *,
        amount: Decimal,
        occurred_at: datetime,
        window_hours: int = 48,
        account_id: uuid.UUID | None = None,
    ) -> list[Transaction]:
        out: list[Transaction] = []
        for tx in self.store.transactions.values():
            if tx.user_id != user_id:
                continue
            if account_id is not None and tx.account_id != account_id:
                continue
            if (
                tx.amount == amount
                and abs((tx.occurred_at - occurred_at).total_seconds()) <= window_hours * 3600
            ):
                out.append(tx)
        return out

    async def get_by_id_for_user(
        self, tx_id: uuid.UUID, user_id: uuid.UUID, **_kwargs: Any
    ) -> Transaction | None:
        tx = self.store.transactions.get(tx_id)
        if tx and tx.user_id == user_id:
            tx.sources = [s for s in self.store.sources.values() if s.transaction_id == tx.id]
            return tx
        return None

    async def add(self, tx: Transaction) -> Transaction:
        _stamp(tx)
        self.store.transactions[tx.id] = tx
        return tx


class _FakeSourceRepo:
    def __init__(self, store: _ImportStore) -> None:
        self.store = store

    async def get_by_user_source_ref(
        self, user_id: uuid.UUID, *, source_type: TransactionSourceType, external_ref: str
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
        self, tx_id: uuid.UUID, user_id: uuid.UUID
    ) -> list[TransactionSource]:
        return [
            s
            for s in self.store.sources.values()
            if s.transaction_id == tx_id and s.user_id == user_id
        ]

    async def add(self, src: TransactionSource) -> TransactionSource:
        _stamp(src)
        self.store.sources[src.id] = src
        return src


class _FakeMatchRepo:
    def __init__(self, store: _ImportStore) -> None:
        self.store = store

    async def add(self, m: TransactionMatch) -> TransactionMatch:
        _stamp(m)
        self.store.matches[m.id] = m
        return m


class _FakeMerchantRepo:
    def __init__(self, store: _ImportStore) -> None:
        self.store = store

    async def get_by_normalized_key(
        self, user_id: uuid.UUID, key: str, **_kwargs: Any
    ) -> Merchant | None:
        for m in self.store.merchants.values():
            if m.user_id == user_id and m.normalized_key == key:
                return m
        return None

    async def list_by_user(self, user_id: uuid.UUID, **_kwargs: Any) -> tuple[list[Merchant], int]:
        rows = [m for m in self.store.merchants.values() if m.user_id == user_id]
        return rows, len(rows)

    async def add(self, m: Merchant) -> Merchant:
        _stamp(m)
        m.aliases = []
        self.store.merchants[m.id] = m
        return m

    async def flush(self) -> None:
        return None


class _FakeAliasRepo:
    def __init__(self, store: _ImportStore) -> None:
        self.store = store

    async def get_by_normalized_alias(self, user_id: uuid.UUID, key: str) -> MerchantAlias | None:
        for al in self.store.aliases.values():
            if al.user_id == user_id and al.normalized_alias == key:
                al.merchant = self.store.merchants.get(al.merchant_id)  # type: ignore[assignment]
                return al
        return None

    async def add(self, al: MerchantAlias) -> MerchantAlias:
        _stamp(al)
        self.store.aliases[al.id] = al
        return al

    async def flush(self) -> None:
        return None


@pytest.mark.unit
async def test_statement_import_autocreates_account_reconciles_gmail_and_updates_balance() -> None:
    """Preview + Commit creates missing account, merges Gmail match & updates balance."""
    user = User(
        id=uuid.uuid4(), email="aayush@example.com", full_name="Aayush Soni", default_currency="INR"
    )
    store = _ImportStore(user)

    # Pre-existing Kotak account with stale balance 6000.00 and a Gmail-origin Zepto transaction
    kotak = FinancialAccount(
        id=uuid.uuid4(),
        user_id=user.id,
        name="Kotak Mahindra Bank XX6392",
        account_type=AccountType.BANK,
        institution="Kotak Mahindra Bank",
        masked_number="XX6392",
        currency="INR",
        current_balance=Decimal("6000.00"),
        balance_as_of=datetime(2026, 9, 1, 0, 0, tzinfo=UTC),
        is_active=True,
    )
    kotak.credit_card = None
    store.accounts[kotak.id] = kotak

    gmail_tx = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        account_id=kotak.id,
        direction=TransactionDirection.DEBIT,
        kind=TransactionKind.EXPENSE,
        amount=Decimal("298.00"),
        currency="INR",
        occurred_at=datetime(2026, 9, 1, 18, 0, tzinfo=UTC),
        merchant_name="Zepto",
        description="Zepto grocery order #991",
        payment_method=PaymentMethod.UPI,
        status=TransactionStatus.POSTED,
    )
    store.transactions[gmail_tx.id] = gmail_tx
    store.sources[uuid.uuid4()] = TransactionSource(
        id=uuid.uuid4(),
        user_id=user.id,
        transaction_id=gmail_tx.id,
        source_type=TransactionSourceType.GMAIL_EMAIL,
        external_ref="gmail:msg-zepto-1",
        is_primary=True,
    )

    svc = StatementImportService(_FakeSession())  # type: ignore[arg-type]
    svc.account_repo = _FakeAccountRepo(store)  # type: ignore[assignment]
    svc.card_repo = _FakeCardRepo(store)  # type: ignore[assignment]
    svc.statement_repo = _FakeStatementRepo(store)  # type: ignore[assignment]
    svc.statement_service.statement_repo = svc.statement_repo
    svc.statement_service.account_repo = svc.account_repo
    svc.tx_repo = _FakeTxRepo(store)  # type: ignore[assignment]
    svc.source_repo = _FakeSourceRepo(store)  # type: ignore[assignment]
    svc.match_repo = _FakeMatchRepo(store)  # type: ignore[assignment]
    svc.merchant_service.merchant_repo = _FakeMerchantRepo(store)  # type: ignore[assignment]
    svc.merchant_service.alias_repo = _FakeAliasRepo(store)  # type: ignore[assignment]
    svc.categorization_service.merchant_service = svc.merchant_service
    svc.categorization_service.merchant_repo = svc.merchant_service.merchant_repo

    kotak_csv = "\n".join(
        [
            "Account Statement,01 Sep 2026 - 30 Nov 2026",
            "Account No.,5848696392",
            "IFSC Code,KKBK0003547",
            "#,Date,Description,Chq/Ref. No.,Withdrawal (Dr.),Deposit (Cr.),Balance",
            '-,-,Opening Balance,-,-,-,"1,332.58"',
            '1,01 Sep 2026,UPI/ZEPTONOW/HDFC/173921272434/UPI,UPI-624407137602,298.00,,"1,034.58"',
            (
                '2,02 Sep 2026,UPI/AAYUSH SONI/ICIC/661013318332/Paid via CRE,'
                'UPI-624431736154,,"15,000.00","16,034.58"'
            ),
            (
                '3,03 Nov 2026,UPI/CRED Club/XXclub@axisb/payment,'
                'UPI-670429032949,"7,008.80",,"9,025.78"'
            ),
        ]
    ).encode("utf-8")
    b64 = base64.b64encode(kotak_csv).decode("ascii")

    preview = await svc.preview_import(
        user,
        StatementImportPreviewRequest(file_name="kotak_sep_nov.csv", content_base64=b64),
    )
    assert preview.status == "ready"
    assert preview.detected_account is not None
    assert preview.detected_account.matched_account_id == kotak.id
    assert preview.validation is not None
    assert preview.validation.status == "balanced"
    assert preview.validation.matched_gmail_lines == 1
    assert preview.validation.new_lines == 2

    # Self-transfer + CRED bill payment kinds classified cleanly
    assert preview.lines[0].reconcile_status == "matched_email"
    assert preview.lines[0].matched_transaction_id == gmail_tx.id
    assert preview.lines[1].kind == TransactionKind.TRANSFER
    assert preview.lines[2].kind == TransactionKind.CARD_PAYMENT

    commit_res = await svc.commit_import(
        user,
        StatementImportCommitRequest(
            file_name="kotak_sep_nov.csv",
            content_base64=b64,
            account_id=kotak.id,
            statement_type=StatementType.BANK,
            statement_period_start=preview.statement_period_start,
            statement_period_end=preview.statement_period_end,
            opening_balance=Decimal("1332.58"),
            closing_balance=Decimal("9025.78"),
            total_debits=preview.validation.total_debits,
            total_credits=preview.validation.total_credits,
            update_account_balance=True,
            index_rag=False,
            lines=[
                StatementImportCommitLine(
                    row_index=ln.row_index,
                    occurred_at=ln.occurred_at,
                    description=ln.description,
                    cleaned_description=ln.cleaned_description,
                    merchant_name=ln.merchant_name,
                    amount=ln.amount,
                    currency=ln.currency,
                    direction=ln.direction,
                    kind=ln.kind,
                    payment_method=ln.payment_method,
                    category=ln.category,
                    subcategory=ln.subcategory,
                    reference_number=ln.reference_number,
                    external_ref=ln.external_ref,
                    matched_transaction_id=ln.matched_transaction_id,
                    include=ln.include,
                )
                for ln in preview.lines
            ],
        ),
    )
    assert commit_res.account_id == kotak.id
    assert commit_res.created_transactions == 2
    assert commit_res.matched_email_transactions == 1
    # Gmail transaction preserved Zepto name & description and became RECONCILED
    assert gmail_tx.status == TransactionStatus.RECONCILED
    assert gmail_tx.merchant_name == "Zepto"
    assert kotak.current_balance == Decimal("9025.78")

    # Test auto-creating a brand-new ICICI account when not yet in user's accounts
    icici_csv = "\n".join(
        [
            "Statement of Transactions in Account no. 531701500331 in INR",
            (
                "S No.,Transaction Date,Transaction Remarks,"
                "Withdrawal Amount (INR),Deposit Amount (INR),Balance (INR)"
            ),
            (
                "1,01.12.2026,Fund transfer INF/INFT/04689/MECHLIN TECHNOLOGIES/Salary Nov 26,"
                ",39672.00,41999.56"
            ),
            "2,09.12.2026,CRED Club UPI/CRED/XXclub@axisb/payment,26649.58,,15349.98",
        ]
    ).encode("utf-8")
    icici_b64 = base64.b64encode(icici_csv).decode("ascii")
    icici_prev = await svc.preview_import(
        user,
        StatementImportPreviewRequest(file_name="icici_dec.csv", content_base64=icici_b64),
    )
    assert icici_prev.detected_account is not None
    assert icici_prev.detected_account.action == "create_new"
    assert icici_prev.detected_account.institution == "ICICI Bank"
    assert icici_prev.detected_account.last_four_digits == "0331"

    icici_commit = await svc.commit_import(
        user,
        StatementImportCommitRequest(
            file_name="icici_dec.csv",
            content_base64=icici_b64,
            create_account=True,
            account_name=icici_prev.detected_account.suggested_name,
            account_type=AccountType.BANK,
            institution="ICICI Bank",
            masked_number="XX0331",
            last_four_digits="0331",
            currency="INR",
            statement_type=StatementType.BANK,
            statement_period_start=icici_prev.statement_period_start,
            statement_period_end=icici_prev.statement_period_end,
            closing_balance=Decimal("15349.98"),
            index_rag=False,
            lines=[
                StatementImportCommitLine(
                    row_index=ln.row_index,
                    occurred_at=ln.occurred_at,
                    description=ln.description,
                    cleaned_description=ln.cleaned_description,
                    merchant_name=ln.merchant_name,
                    amount=ln.amount,
                    currency=ln.currency,
                    direction=ln.direction,
                    kind=ln.kind,
                    payment_method=ln.payment_method,
                    category=ln.category,
                    subcategory=ln.subcategory,
                    reference_number=ln.reference_number,
                    external_ref=ln.external_ref,
                    matched_transaction_id=ln.matched_transaction_id,
                    include=ln.include,
                )
                for ln in icici_prev.lines
            ],
        ),
    )
    assert icici_commit.account_created is True
    assert icici_commit.created_transactions == 2
    created_acc = store.accounts[icici_commit.account_id]
    assert created_acc.institution == "ICICI Bank"
    assert created_acc.current_balance == Decimal("15349.98")


class _FakeJobRepo:
    def __init__(self) -> None:
        self.jobs: dict[uuid.UUID, IngestionJob] = {}

    async def create_job(self, **kwargs: Any) -> IngestionJob:
        job = IngestionJob(
            id=uuid.uuid4(),
            user_id=kwargs["user_id"],
            connection_id=kwargs.get("connection_id"),
            email_sync_id=kwargs.get("email_sync_id"),
            job_type=kwargs["job_type"],
            status=IngestionJobStatus.PENDING,
            search_query=kwargs.get("search_query"),
            max_retries=3,
            retry_count=0,
            messages_discovered=0,
            messages_processed=0,
            messages_skipped=0,
            messages_failed=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        self.jobs[job.id] = job
        return job

    async def get_by_id_for_user(
        self, job_id: uuid.UUID, user_id: uuid.UUID
    ) -> IngestionJob | None:
        j = self.jobs.get(job_id)
        return j if j and j.user_id == user_id else None

    async def mark_completed(self, job: IngestionJob, **_kwargs: Any) -> IngestionJob:
        job.status = IngestionJobStatus.COMPLETED
        job.completed_at = datetime.now(UTC)
        return job

    async def mark_failed(
        self,
        job: IngestionJob,
        *,
        error_code: str,
        error_message: str,
        **_kwargs: Any,
    ) -> IngestionJob:
        job.status = IngestionJobStatus.FAILED
        job.error_code = error_code
        job.error_message = error_message
        return job


@pytest.mark.unit
async def test_statement_background_worker_preview_job_roundtrip() -> None:
    """Queueing a STATEMENT_UPLOAD job executes via worker helper & exposes typed result."""
    user = User(
        id=uuid.uuid4(),
        email="worker-stmt@example.com",
        full_name="Aayush Soni",
        default_currency="INR",
    )
    store = _ImportStore(user)
    svc = StatementImportService(_FakeSession())  # type: ignore[arg-type]
    svc.account_repo = _FakeAccountRepo(store)  # type: ignore[assignment]
    svc.card_repo = _FakeCardRepo(store)  # type: ignore[assignment]
    svc.statement_repo = _FakeStatementRepo(store)  # type: ignore[assignment]
    svc.statement_service.statement_repo = svc.statement_repo
    svc.statement_service.account_repo = svc.account_repo
    svc.tx_repo = _FakeTxRepo(store)  # type: ignore[assignment]
    svc.source_repo = _FakeSourceRepo(store)  # type: ignore[assignment]
    svc.match_repo = _FakeMatchRepo(store)  # type: ignore[assignment]
    svc.merchant_service.merchant_repo = _FakeMerchantRepo(store)  # type: ignore[assignment]
    svc.merchant_service.alias_repo = _FakeAliasRepo(store)  # type: ignore[assignment]
    svc.categorization_service.merchant_service = svc.merchant_service
    svc.categorization_service.merchant_repo = svc.merchant_service.merchant_repo
    job_repo = _FakeJobRepo()
    svc.job_repo = job_repo  # type: ignore[assignment]

    csv_bytes = "\n".join(
        [
            "Account No.,5848696392",
            "IFSC Code,KKBK0003547",
            "Date,Description,Withdrawal (Dr.),Deposit (Cr.),Balance",
            "01 Sep 2026,UPI/ZEPTONOW/HDFC/173921/UPI,298.00,,1034.58",
        ]
    ).encode("utf-8")
    b64 = base64.b64encode(csv_bytes).decode("ascii")

    queued = await svc.queue_preview_job(
        user,
        StatementImportPreviewRequest(file_name="kotak.csv", content_base64=b64),
    )
    assert queued.status == IngestionJobStatus.PENDING
    job = job_repo.jobs[queued.job_id]
    assert job.job_type == IngestionJobType.STATEMENT_UPLOAD

    await svc.execute_queued_statement_job(user, job)
    assert job.search_query is None  # raw payload cleared cleanly after execution
    polled = await svc.get_import_job_status(user, queued.job_id)
    assert polled.status == IngestionJobStatus.COMPLETED
    assert polled.action == "preview"
    assert polled.preview_result is not None
    assert len(polled.preview_result.lines) == 1
    assert polled.preview_result.lines[0].merchant_name == "Zepto"
