"""Repository for ScheduledSpend recurring rules and due-date queries."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.scheduled_spend import RecurrenceFrequency, RecurringPatternKind, ScheduledSpend
from app.repositories.base import BaseRepository


class ScheduledSpendRepository(BaseRepository[ScheduledSpend]):
    """Data-access layer for user recurring spend and income rules."""

    model = ScheduledSpend

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_id_for_user(
        self,
        rule_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> ScheduledSpend | None:
        """Fetch a ScheduledSpend rule scoped to ``user_id``."""
        stmt = select(ScheduledSpend).where(
            ScheduledSpend.id == rule_id,
            ScheduledSpend.user_id == user_id,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_pattern_key(
        self,
        user_id: uuid.UUID,
        pattern_key: str,
    ) -> ScheduledSpend | None:
        """Look up an existing recurring rule for idempotent upsert by ``pattern_key``."""
        stmt = select(ScheduledSpend).where(
            ScheduledSpend.user_id == user_id,
            ScheduledSpend.pattern_key == pattern_key,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        pattern_kind: RecurringPatternKind | None = None,
        frequency: RecurrenceFrequency | None = None,
        active_only: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[ScheduledSpend], int]:
        """List recurring rules owned by ``user_id`` ordered by next due date."""
        filters = [ScheduledSpend.user_id == user_id]
        if active_only:
            filters.append(ScheduledSpend.is_active.is_(True))
        if pattern_kind is not None:
            filters.append(ScheduledSpend.pattern_kind == pattern_kind)
        if frequency is not None:
            filters.append(ScheduledSpend.frequency == frequency)

        count_stmt = select(func.count()).select_from(ScheduledSpend).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar_one() or 0

        stmt = (
            select(ScheduledSpend)
            .where(*filters)
            .order_by(ScheduledSpend.next_due_date.asc(), ScheduledSpend.name.asc())
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all()), total
