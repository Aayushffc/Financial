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
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.repositories import (
    CreditCardRepository,
    EmailAttachmentRepository,
    EmailSyncRepository,
    FinancialAccountRepository,
    FinancialConnectionRepository,
    IngestionJobRepository,
    OAuthCredentialRepository,
    RawFinancialRecordRepository,
    TransactionRepository,
    TransactionSourceRepository,
    UserRepository,
)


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
