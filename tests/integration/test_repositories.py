"""Integration tests against Neon PostgreSQL using rollback-isolated transactions."""

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import settings
from app.core.security import decrypt_secret, encrypt_secret
from app.models.credit_card import CardNetwork, CreditCard
from app.models.email_attachment import AttachmentProcessingStatus, EmailAttachment
from app.models.financial_account import AccountType, FinancialAccount
from app.models.financial_connection import ConnectionProvider, ConnectionStatus
from app.models.ingestion_job import IngestionJobStatus, IngestionJobType
from app.models.raw_financial_record import (
    EmailClassification,
    RawFinancialRecord,
    RawSourceType,
    RecordProcessingStatus,
)
from app.models.statement import StatementProcessingStatus, StatementType
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_match import MatchStatus
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.models.transfer import TransferStatus, TransferType
from app.models.user import User
from app.repositories import (
    CreditCardRepository,
    EmailAttachmentRepository,
    EmailSyncRepository,
    FinancialAccountRepository,
    FinancialConnectionRepository,
    IngestionJobRepository,
    OAuthCredentialRepository,
    RawFinancialRecordRepository,
    StatementRepository,
    TransactionMatchRepository,
    TransactionRepository,
    TransactionSourceRepository,
    TransferRepository,
    UserRepository,
)
from app.schemas.statement import StatementCreate
from app.schemas.transaction_match import CandidateMatchEvaluateRequest
from app.schemas.transfer import TransferCreate
from app.services.statement_service import StatementService
from app.services.transaction_match_service import TransactionMatchService
from app.services.transfer_service import TransferService


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession]:
    """Provide a transactional AsyncSession against Neon that always rolls back."""
    test_engine = create_async_engine(settings.async_database_url)
    async with test_engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(
            bind=conn,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            await trans.rollback()
    await test_engine.dispose()


@pytest.mark.integration
async def test_connection_and_encrypted_credential_lifecycle(db_session: AsyncSession) -> None:
    """Verify user creation, Gmail connection persistence, and credential upsert."""
    user_repo = UserRepository(db_session)
    conn_repo = FinancialConnectionRepository(db_session)
    cred_repo = OAuthCredentialRepository(db_session)

    user, created = await user_repo.get_or_create_dev_user(
        email="integration-test@finsight.local",
        full_name="Integration User",
    )
    assert created is True

    connection = await conn_repo.create_connection(
        user_id=user.id,
        provider=ConnectionProvider.GMAIL,
        account_email="SampleUser@Gmail.com",
        external_account_id="google-sub-123",
        status=ConnectionStatus.ACTIVE,
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
    )
    assert connection.account_email == "sampleuser@gmail.com"

    expires = datetime.now(UTC) + timedelta(hours=1)
    cred = await cred_repo.upsert_for_connection(
        connection_id=connection.id,
        encrypted_access_token=encrypt_secret("access-1"),
        encrypted_refresh_token=encrypt_secret("refresh-1"),
        expires_at=expires,
        scope="https://www.googleapis.com/auth/gmail.readonly",
    )
    assert decrypt_secret(cred.encrypted_access_token) == "access-1"
    assert cred.encrypted_refresh_token is not None
    assert decrypt_secret(cred.encrypted_refresh_token) == "refresh-1"

    updated_cred = await cred_repo.upsert_for_connection(
        connection_id=connection.id,
        encrypted_access_token=encrypt_secret("access-2"),
        encrypted_refresh_token=None,
        expires_at=expires + timedelta(hours=1),
    )
    assert decrypt_secret(updated_cred.encrypted_access_token) == "access-2"
    assert updated_cred.encrypted_refresh_token is not None
    assert decrypt_secret(updated_cred.encrypted_refresh_token) == "refresh-1"

    loaded = await conn_repo.get_by_id_for_user(
        connection.id,
        user.id,
        include_credential=True,
    )
    assert loaded is not None
    assert loaded.oauth_credential is not None
    assert loaded.oauth_credential.id == updated_cred.id


@pytest.mark.integration
async def test_phase2_ingestion_persistence_and_tenant_isolation(
    db_session: AsyncSession,
) -> None:
    """Verify full persistence chain and DB-enforced composite FK tenant isolation."""
    user_repo = UserRepository(db_session)
    conn_repo = FinancialConnectionRepository(db_session)
    sync_repo = EmailSyncRepository(db_session)
    job_repo = IngestionJobRepository(db_session)
    record_repo = RawFinancialRecordRepository(db_session)
    attachment_repo = EmailAttachmentRepository(db_session)

    user_a, _ = await user_repo.get_or_create_dev_user(
        email="phase2-a@finsight.local",
        full_name="Phase2 User A",
    )
    user_b, _ = await user_repo.get_or_create_dev_user(
        email="phase2-b@finsight.local",
        full_name="Phase2 User B",
    )
    connection = await conn_repo.create_connection(
        user_id=user_a.id,
        provider=ConnectionProvider.GMAIL,
        account_email="phase2@gmail.com",
        status=ConnectionStatus.ACTIVE,
    )

    sync_state = await sync_repo.get_or_create_for_connection(
        user_id=user_a.id,
        connection_id=connection.id,
        initial_sync_lookback_days=365,
    )
    job = await job_repo.create_job(
        user_id=user_a.id,
        connection_id=connection.id,
        email_sync_id=sync_state.id,
        job_type=IngestionJobType.INITIAL_SYNC,
        search_query="newer_than:365d ({statement})",
    )
    await job_repo.mark_running(job)
    assert job.status == IngestionJobStatus.RUNNING

    attachment = EmailAttachment(
        user_id=user_a.id,
        gmail_attachment_id="att-pg-1",
        filename="hdfc_statement.pdf",
        mime_type="application/pdf",
        file_size=4096,
        content_hash=None,
        storage_location=None,
        is_password_protected=False,
        password_hint="first 4 letters of your name followed by DDMM",
        processing_status=AttachmentProcessingStatus.PENDING,
    )
    record = RawFinancialRecord(
        user_id=user_a.id,
        connection_id=connection.id,
        ingestion_job_id=job.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="gmail-msg-101",
        gmail_message_id="gmail-msg-101",
        gmail_thread_id="gmail-thr-101",
        history_id="5001",
        sender="HDFC Bank <alerts@hdfcbank.net>",
        sender_email="alerts@hdfcbank.net",
        subject="Credit Card Statement",
        received_at=datetime.now(UTC),
        raw_content="Your statement is attached.",
        content_hash="deadbeef" * 8,
        is_redacted=True,
        retained_until=datetime.now(UTC) + timedelta(days=365),
        classification=EmailClassification.STATEMENT,
        processing_status=RecordProcessingStatus.CLASSIFIED,
        retry_count=0,
        attachments=[attachment],
    )
    await record_repo.add(record)
    await job_repo.mark_completed(job, cursor_after="5001")
    await sync_repo.mark_completed(
        sync_state,
        synced_at=datetime.now(UTC),
        last_history_id="5001",
        mark_initial_completed=True,
    )

    existing_ids = await record_repo.get_existing_source_ids(
        connection.id,
        source_type=RawSourceType.GMAIL,
        source_record_ids=["gmail-msg-101", "gmail-msg-999"],
    )
    assert existing_ids == {"gmail-msg-101"}

    loaded_record = await record_repo.get_by_id_for_user(record.id, user_a.id)
    assert loaded_record is not None
    assert len(loaded_record.attachments) == 1
    assert loaded_record.attachments[0].storage_location is None
    assert (
        await attachment_repo.get_by_record_and_gmail_id(record.id, "att-pg-1")
    ) is not None

    # Composite FK tenant isolation: User B cannot attach a record to User A's connection.
    async with db_session.begin_nested():
        cross_tenant_record = RawFinancialRecord(
            user_id=user_b.id,
            connection_id=connection.id,
            source_type=RawSourceType.GMAIL,
            source_record_id="cross-tenant-msg",
            sender="attacker@example.com",
            subject="Cross tenant attempt",
            received_at=datetime.now(UTC),
            content_hash="0" * 64,
        )
        with pytest.raises(IntegrityError):
            await record_repo.add(cross_tenant_record)


@pytest.mark.integration
async def test_phase3_core_ledger_persistence_and_constraints(
    db_session: AsyncSession,
) -> None:
    """Verify PostgreSQL persistence, composite FK tenant isolation, and check constraints."""
    user_repo = UserRepository(db_session)
    account_repo = FinancialAccountRepository(db_session)
    card_repo = CreditCardRepository(db_session)
    tx_repo = TransactionRepository(db_session)
    source_repo = TransactionSourceRepository(db_session)
    raw_repo = RawFinancialRecordRepository(db_session)

    user_a, _ = await user_repo.get_or_create_dev_user(
        email=f"ledger-a-{uuid.uuid4()}@example.com",
        full_name="Ledger User A",
    )
    user_b, _ = await user_repo.get_or_create_dev_user(
        email=f"ledger-b-{uuid.uuid4()}@example.com",
        full_name="Ledger User B",
    )

    bank_acc = FinancialAccount(
        user_id=user_a.id,
        name="SBI Savings",
        account_type=AccountType.BANK,
        currency="INR",
        current_balance=Decimal("50000.00"),
        is_active=True,
    )
    card_acc = FinancialAccount(
        user_id=user_a.id,
        name="Axis Ace",
        account_type=AccountType.CREDIT_CARD,
        currency="INR",
        current_balance=Decimal("12000.00"),
        is_active=True,
    )
    await account_repo.add(bank_acc)
    await account_repo.add(card_acc)

    card = CreditCard(
        user_id=user_a.id,
        account_id=card_acc.id,
        card_network=CardNetwork.VISA,
        last_four_digits="5678",
        credit_limit=Decimal("100000.00"),
        statement_day=15,
        payment_due_day=5,
        grace_period_days=3,
        is_active=True,
    )
    await card_repo.add(card)

    raw_rec = RawFinancialRecord(
        user_id=user_a.id,
        source_type=RawSourceType.GMAIL,
        source_record_id=f"pg-msg-{uuid.uuid4()}",
        gmail_message_id=f"pg-msg-{uuid.uuid4()}",
        sender="alerts@axisbank.com",
        subject="Card Alert",
        received_at=datetime(2026, 3, 5, 10, 0, tzinfo=UTC),
        content_hash="abcd" * 16,
    )
    await raw_repo.add(raw_rec)

    tx = Transaction(
        user_id=user_a.id,
        account_id=card_acc.id,
        direction=TransactionDirection.DEBIT,
        kind=TransactionKind.EXPENSE,
        amount=Decimal("2500.00"),
        currency="INR",
        occurred_at=datetime(2026, 3, 5, 10, 5, tzinfo=UTC),
        merchant_name="Amazon",
        description="Electronics purchase",
        payment_method=PaymentMethod.CREDIT_CARD,
        status=TransactionStatus.POSTED,
    )
    await tx_repo.add(tx)

    src = TransactionSource(
        user_id=user_a.id,
        transaction_id=tx.id,
        raw_financial_record_id=raw_rec.id,
        source_type=TransactionSourceType.GMAIL_EMAIL,
        external_ref=f"gmail:{raw_rec.source_record_id}",
        is_primary=True,
        confidence=Decimal("0.920"),
    )
    await source_repo.add(src)

    sums = await account_repo.sum_balances_by_type(user_a.id)
    assert sums[AccountType.BANK] == Decimal("50000.00")
    assert sums[AccountType.CREDIT_CARD] == Decimal("12000.00")

    debits, credits = await card_repo.sum_cycle_activity(
        card_acc.id,
        user_a.id,
        cycle_start=datetime(2026, 2, 16, 0, 0, tzinfo=UTC),
        cycle_end=datetime(2026, 3, 15, 23, 59, 59, tzinfo=UTC),
    )
    assert debits == Decimal("2500.00")
    assert credits == Decimal("0.00")

    # Composite FK tenant isolation: User B cannot attach a card or transaction to User A's account
    async with db_session.begin_nested():
        with pytest.raises(IntegrityError):
            await card_repo.add(
                CreditCard(
                    user_id=user_b.id,
                    account_id=bank_acc.id,
                    card_network=CardNetwork.RUPAY,
                    last_four_digits="1111",
                    credit_limit=Decimal("25000.00"),
                    statement_day=10,
                    payment_due_day=25,
                )
            )

    async with db_session.begin_nested():
        with pytest.raises(IntegrityError):
            await tx_repo.add(
                Transaction(
                    user_id=user_b.id,
                    account_id=card_acc.id,
                    direction=TransactionDirection.DEBIT,
                    kind=TransactionKind.EXPENSE,
                    amount=Decimal("100.00"),
                    occurred_at=datetime.now(UTC),
                    payment_method=PaymentMethod.CREDIT_CARD,
                )
            )

    # Check constraints enforced by PostgreSQL
    async with db_session.begin_nested():
        with pytest.raises(IntegrityError):
            await tx_repo.add(
                Transaction(
                    user_id=user_a.id,
                    account_id=card_acc.id,
                    direction=TransactionDirection.DEBIT,
                    kind=TransactionKind.EXPENSE,
                    amount=Decimal("0.00"),
                    occurred_at=datetime.now(UTC),
                    payment_method=PaymentMethod.CREDIT_CARD,
                )
            )

    async with db_session.begin_nested():
        with pytest.raises(IntegrityError):
            await card_repo.add(
                CreditCard(
                    user_id=user_a.id,
                    account_id=bank_acc.id,
                    card_network=CardNetwork.VISA,
                    last_four_digits="12ab",
                    credit_limit=Decimal("25000.00"),
                    statement_day=32,
                    payment_due_day=5,
                )
            )

    # RESTRICT FK prevents deleting an account that has transactions
    async with db_session.begin_nested():
        with pytest.raises(IntegrityError):
            await account_repo.delete(card_acc)


@pytest.mark.integration
async def test_phase3_batch2_statements_transfers_and_matches(
    db_session: AsyncSession,
) -> None:
    """Verify Batch 2 Neon PostgreSQL persistence, constraints, transfers, and matching."""
    user_repo = UserRepository(db_session)
    account_repo = FinancialAccountRepository(db_session)
    tx_repo = TransactionRepository(db_session)
    source_repo = TransactionSourceRepository(db_session)
    stmt_repo = StatementRepository(db_session)
    transfer_repo = TransferRepository(db_session)
    match_repo = TransactionMatchRepository(db_session)
    _ = (stmt_repo, transfer_repo, match_repo)

    user_a, _ = await user_repo.get_or_create_dev_user(
        email=f"batch2-a-{uuid.uuid4()}@example.com",
        full_name="Batch2 User A",
    )
    user_b, _ = await user_repo.get_or_create_dev_user(
        email=f"batch2-b-{uuid.uuid4()}@example.com",
        full_name="Batch2 User B",
    )

    savings = FinancialAccount(
        user_id=user_a.id,
        name="HDFC Savings",
        account_type=AccountType.BANK,
        currency="INR",
        current_balance=Decimal("60000.00"),
        is_active=True,
    )
    card_acc = FinancialAccount(
        user_id=user_a.id,
        name="SBI SimplyCLICK",
        account_type=AccountType.CREDIT_CARD,
        currency="INR",
        current_balance=Decimal("12000.00"),
        is_active=True,
    )
    await account_repo.add(savings)
    await account_repo.add(card_acc)

    stmt_svc = StatementService(db_session)
    transfer_svc = TransferService(db_session)
    match_svc = TransactionMatchService(db_session)

    # 1. Statement registration & duplicate hash detection on PostgreSQL
    file_hash = f"{uuid.uuid4().hex}{uuid.uuid4().hex}"
    reg_1 = await stmt_svc.register_statement(
        user_a,
        StatementCreate(
            account_id=savings.id,
            statement_type=StatementType.BANK,
            file_name="hdfc-apr.pdf",
            file_hash=file_hash,
            opening_balance=Decimal("60000.00"),
            closing_balance=Decimal("50000.00"),
            statement_period_start=datetime(2026, 4, 1, tzinfo=UTC).date(),
            statement_period_end=datetime(2026, 4, 30, tzinfo=UTC).date(),
            processing_status=StatementProcessingStatus.COMPLETED,
        ),
    )
    assert reg_1.duplicate_detected is False

    reg_dup = await stmt_svc.register_statement(
        user_a,
        StatementCreate(
            account_id=savings.id,
            statement_type=StatementType.BANK,
            file_name="hdfc-apr-dup.pdf",
            file_hash=file_hash,
        ),
    )
    assert reg_dup.duplicate_detected is True
    assert reg_dup.statement.id == reg_1.statement.id

    # Cross-tenant DB isolation: User B cannot link a statement to User A's account
    async with db_session.begin_nested():
        with pytest.raises(IntegrityError):
            await stmt_repo.add(
                StatementService(db_session).statement_repo.model(
                    user_id=user_b.id,
                    account_id=savings.id,
                    statement_type=StatementType.BANK,
                    file_name="evil.pdf",
                    file_hash="e" * 64,
                )
            )

    # 2. Credit card bill settlement & reversal preserving original transactions
    bill_pay = await transfer_svc.create_transfer(
        user_a,
        TransferCreate(
            from_account_id=savings.id,
            to_account_id=card_acc.id,
            transfer_type=TransferType.CARD_BILL_PAYMENT,
            amount=Decimal("10000.00"),
            occurred_at=datetime(2026, 4, 5, 10, 0, tzinfo=UTC),
        ),
    )
    assert savings.current_balance == Decimal("50000.00")
    assert card_acc.current_balance == Decimal("2000.00")

    reconcile = await stmt_svc.reconcile_statement(user_a, reg_1.statement.id)
    assert reconcile.is_balanced is True
    assert reconcile.ledger_debits == Decimal("10000.00")

    reversed_tr = await transfer_svc.reverse_transfer(user_a, bill_pay.id)
    assert reversed_tr.status == TransferStatus.REVERSED
    assert savings.current_balance == Decimal("60000.00")
    assert card_acc.current_balance == Decimal("12000.00")
    assert await tx_repo.get_by_id_for_user(bill_pay.outgoing_transaction_id, user_a.id) is not None
    assert await tx_repo.get_by_id_for_user(bill_pay.incoming_transaction_id, user_a.id) is not None

    # 3. Same event in Gmail + Statement consolidates onto one canonical Transaction
    amz_tx = Transaction(
        user_id=user_a.id,
        account_id=card_acc.id,
        direction=TransactionDirection.DEBIT,
        kind=TransactionKind.EXPENSE,
        amount=Decimal("1500.00"),
        currency="INR",
        occurred_at=datetime(2026, 4, 6, 15, 0, tzinfo=UTC),
        merchant_name="Amazon",
        description="Amazon order",
        payment_method=PaymentMethod.CREDIT_CARD,
        status=TransactionStatus.POSTED,
    )
    await tx_repo.add(amz_tx)
    await source_repo.add(
        TransactionSource(
            user_id=user_a.id,
            transaction_id=amz_tx.id,
            source_type=TransactionSourceType.GMAIL_EMAIL,
            external_ref=f"gmail:pg-amz-{uuid.uuid4()}",
            is_primary=True,
        )
    )

    eval_match = await match_svc.evaluate_candidate(
        user_a,
        CandidateMatchEvaluateRequest(
            account_id=card_acc.id,
            amount=Decimal("1500.00"),
            occurred_at=datetime(2026, 4, 6, 16, 0, tzinfo=UTC),
            merchant_name="AMAZON INDIA",
            source_type=TransactionSourceType.CARD_STATEMENT_LINE,
            external_ref=f"stmt:pg-amz-{uuid.uuid4()}",
            statement_id=reg_1.statement.id,
        ),
    )
    assert eval_match.outcome == "auto_confirmed"
    assert eval_match.match is not None
    assert eval_match.match.status == MatchStatus.AUTO_CONFIRMED
    assert len(await source_repo.list_by_transaction(amz_tx.id, user_a.id)) == 2

    # Same amount + different merchant is NOT automatically matched
    eval_diff = await match_svc.evaluate_candidate(
        user_a,
        CandidateMatchEvaluateRequest(
            account_id=card_acc.id,
            amount=Decimal("1500.00"),
            occurred_at=datetime(2026, 4, 6, 17, 0, tzinfo=UTC),
            merchant_name="Zomato",
            source_type=TransactionSourceType.CARD_STATEMENT_LINE,
            external_ref=f"stmt:pg-zom-{uuid.uuid4()}",
        ),
    )
    assert eval_diff.outcome == "no_match"
    assert len(await source_repo.list_by_transaction(amz_tx.id, user_a.id)) == 2

    # Keep User type referenced cleanly for strict checks
    assert isinstance(user_b, User)
