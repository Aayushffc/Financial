"""Repository for encrypted OAuthCredential persistence operations."""

import uuid
from datetime import datetime

from sqlalchemy import delete, select

from app.models.oauth_credential import OAuthCredential
from app.repositories.base import BaseRepository


class OAuthCredentialRepository(BaseRepository[OAuthCredential]):
    """Data-access methods for ``oauth_credentials``."""

    model = OAuthCredential

    async def get_by_connection_id(self, connection_id: uuid.UUID) -> OAuthCredential | None:
        """Fetch OAuth credentials associated with a financial connection."""
        stmt = select(OAuthCredential).where(OAuthCredential.connection_id == connection_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def upsert_for_connection(
        self,
        *,
        connection_id: uuid.UUID,
        encrypted_access_token: str,
        encrypted_refresh_token: str | None = None,
        token_type: str = "Bearer",
        expires_at: datetime | None = None,
        scope: str | None = None,
        last_refreshed_at: datetime | None = None,
    ) -> OAuthCredential:
        """Create or update encrypted OAuth tokens for a financial connection.

        Preserves any existing encrypted refresh token when Google omits a new
        ``refresh_token`` during token refresh or re-authorization.
        """
        existing = await self.get_by_connection_id(connection_id)
        if existing is None:
            credential = OAuthCredential(
                connection_id=connection_id,
                encrypted_access_token=encrypted_access_token,
                encrypted_refresh_token=encrypted_refresh_token,
                token_type=token_type,
                expires_at=expires_at,
                scope=scope,
                last_refreshed_at=last_refreshed_at,
            )
            return await self.add(credential)

        existing.encrypted_access_token = encrypted_access_token
        if encrypted_refresh_token is not None:
            existing.encrypted_refresh_token = encrypted_refresh_token
        existing.token_type = token_type
        existing.expires_at = expires_at
        if scope is not None:
            existing.scope = scope
        if last_refreshed_at is not None:
            existing.last_refreshed_at = last_refreshed_at
        await self.flush()
        return existing

    async def delete_by_connection_id(self, connection_id: uuid.UUID) -> None:
        """Remove stored OAuth credentials for a connection."""
        stmt = delete(OAuthCredential).where(OAuthCredential.connection_id == connection_id)
        await self.session.execute(stmt)
        await self.flush()
