"""Pydantic schemas for external provider integrations and OAuth connections."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.models.financial_connection import (
    ConnectionProvider,
    ConnectionStatus,
    FinancialConnection,
)


class GmailConnectResponse(BaseModel):
    """Response returned when initiating a Gmail OAuth flow."""

    provider: ConnectionProvider = ConnectionProvider.GMAIL
    authorization_url: str
    state: str


class FinancialConnectionResponse(BaseModel):
    """Public representation of a user's connected external account."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    provider: ConnectionProvider
    account_email: str | None = None
    display_name: str | None = None
    status: ConnectionStatus
    scopes: list[str]
    last_synced_at: datetime | None = None
    sync_cursor: str | None = None
    last_error: str | None = None
    has_refresh_token: bool = False
    token_expires_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_connection(cls, connection: FinancialConnection) -> "FinancialConnectionResponse":
        """Build a response schema without exposing encrypted token values."""
        cred = connection.oauth_credential
        return cls(
            id=connection.id,
            provider=connection.provider,
            account_email=connection.account_email,
            display_name=connection.display_name,
            status=connection.status,
            scopes=list(connection.scopes),
            last_synced_at=connection.last_synced_at,
            sync_cursor=connection.sync_cursor,
            last_error=connection.last_error,
            has_refresh_token=bool(cred and cred.encrypted_refresh_token),
            token_expires_at=cred.expires_at if cred else None,
            created_at=connection.created_at,
            updated_at=connection.updated_at,
        )


class ConnectionListResponse(BaseModel):
    """Paginated/listed collection of external financial connections."""

    items: list[FinancialConnectionResponse]
    total: int


class GmailProfileVerifyResponse(BaseModel):
    """Live Gmail mailbox verification result."""

    connection_id: uuid.UUID
    account_email: str
    messages_total: int
    threads_total: int
    history_id: str | None = None
    token_refreshed: bool


class DisconnectResponse(BaseModel):
    """Result of disconnecting and revoking an external connection."""

    connection_id: uuid.UUID
    status: ConnectionStatus
    remote_revoked: bool
    message: str
