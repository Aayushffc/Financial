"""Repository for per-connection EmailSync permanent state persistence."""

import uuid
from datetime import datetime

from sqlalchemy import select

from app.models.email_sync import EmailSync
from app.repositories.base import BaseRepository


class EmailSyncRepository(BaseRepository[EmailSync]):
    """Data-access methods for ``email_syncs`` (1:1 per Gmail connection)."""

    model = EmailSync

    async def get_by_connection_id(self, connection_id: uuid.UUID) -> EmailSync | None:
        """Fetch permanent sync state for a single financial connection."""
        stmt = select(EmailSync).where(EmailSync.connection_id == connection_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_or_create_for_connection(
        self,
        *,
        user_id: uuid.UUID,
        connection_id: uuid.UUID,
        initial_sync_lookback_days: int = 365,
        initial_history_id: str | None = None,
    ) -> EmailSync:
        """Return existing connection sync state or initialize a new row."""
        existing = await self.get_by_connection_id(connection_id)
        if existing is not None:
            return existing

        sync_state = EmailSync(
            user_id=user_id,
            connection_id=connection_id,
            initial_sync_lookback_days=initial_sync_lookback_days,
            last_history_id=initial_history_id,
        )
        return await self.add(sync_state)

    async def mark_completed(
        self,
        sync_state: EmailSync,
        *,
        synced_at: datetime,
        last_history_id: str | None = None,
        sync_query: str | None = None,
        mark_initial_completed: bool = False,
    ) -> EmailSync:
        """Record successful sync timestamp, cursor, and initial sync completion."""
        sync_state.last_synced_at = synced_at
        if last_history_id is not None:
            sync_state.last_history_id = last_history_id
        if sync_query is not None:
            sync_state.sync_query = sync_query
        if mark_initial_completed and sync_state.initial_sync_completed_at is None:
            sync_state.initial_sync_completed_at = synced_at
        await self.flush()
        return sync_state
