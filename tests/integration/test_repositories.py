"""Integration tests for User, FinancialConnection, and OAuthCredential repositories."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import settings
from app.core.security import decrypt_secret, encrypt_secret
from app.models.financial_connection import ConnectionProvider, ConnectionStatus
from app.repositories import (
    FinancialConnectionRepository,
    OAuthCredentialRepository,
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

    # Refreshing without a new refresh_token preserves the existing encrypted_refresh_token.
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
