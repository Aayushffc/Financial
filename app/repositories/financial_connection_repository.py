"""Repository for FinancialConnection persistence operations."""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models.financial_connection import (
    ConnectionProvider,
    ConnectionStatus,
    FinancialConnection,
)
from app.repositories.base import BaseRepository


class FinancialConnectionRepository(BaseRepository[FinancialConnection]):
    """Data-access methods for ``financial_connections``."""

    model = FinancialConnection

    async def get_by_id_for_user(
        self,
        connection_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_credential: bool = False,
    ) -> FinancialConnection | None:
        """Fetch a user-owned connection by ID, optionally eager-loading credentials."""
        stmt = select(FinancialConnection).where(
            FinancialConnection.id == connection_id,
            FinancialConnection.user_id == user_id,
        )
        if include_credential:
            stmt = stmt.options(selectinload(FinancialConnection.oauth_credential))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_user_provider_email(
        self,
        *,
        user_id: uuid.UUID,
        provider: ConnectionProvider,
        account_email: str,
    ) -> FinancialConnection | None:
        """Look up an existing connection by user, provider, and external email."""
        normalized = account_email.strip().lower()
        stmt = (
            select(FinancialConnection)
            .where(
                FinancialConnection.user_id == user_id,
                FinancialConnection.provider == provider,
                FinancialConnection.account_email == normalized,
            )
            .options(selectinload(FinancialConnection.oauth_credential))
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        provider: ConnectionProvider | None = None,
    ) -> list[FinancialConnection]:
        """Return all connections belonging to a user, newest first."""
        stmt = (
            select(FinancialConnection)
            .where(FinancialConnection.user_id == user_id)
            .options(selectinload(FinancialConnection.oauth_credential))
            .order_by(FinancialConnection.created_at.desc())
        )
        if provider is not None:
            stmt = stmt.where(FinancialConnection.provider == provider)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def create_connection(
        self,
        *,
        user_id: uuid.UUID,
        provider: ConnectionProvider,
        account_email: str | None = None,
        external_account_id: str | None = None,
        display_name: str | None = None,
        status: ConnectionStatus = ConnectionStatus.PENDING,
        scopes: list[str] | None = None,
    ) -> FinancialConnection:
        """Create and flush a new financial connection record."""
        connection = FinancialConnection(
            user_id=user_id,
            provider=provider,
            account_email=account_email.strip().lower() if account_email else None,
            external_account_id=external_account_id,
            display_name=display_name,
            status=status,
            scopes=list(scopes) if scopes else [],
        )
        return await self.add(connection)

    async def update_status(
        self,
        connection: FinancialConnection,
        *,
        status: ConnectionStatus,
        last_error: str | None = None,
        last_synced_at: datetime | None = None,
        sync_cursor: str | None = None,
    ) -> FinancialConnection:
        """Update status and sync metadata on a connection and flush."""
        connection.status = status
        connection.last_error = last_error
        if last_synced_at is not None:
            connection.last_synced_at = last_synced_at
        if sync_cursor is not None:
            connection.sync_cursor = sync_cursor
        await self.flush()
        return connection
