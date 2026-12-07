"""Repository for TransactionMatch reconciliation candidates and decisions."""

import uuid

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.transaction_match import MatchStatus, TransactionMatch
from app.models.transaction_source import TransactionSourceType
from app.repositories.base import BaseRepository


class TransactionMatchRepository(BaseRepository[TransactionMatch]):
    """Data-access layer for transaction matching and reconciliation records."""

    model = TransactionMatch

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_id_for_user(
        self,
        match_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_transactions: bool = True,
    ) -> TransactionMatch | None:
        """Fetch a TransactionMatch scoped to ``user_id``."""
        stmt = select(TransactionMatch).where(
            TransactionMatch.id == match_id,
            TransactionMatch.user_id == user_id,
        )
        if include_transactions:
            stmt = stmt.options(
                selectinload(TransactionMatch.transaction),
                selectinload(TransactionMatch.matched_transaction),
                selectinload(TransactionMatch.transaction_source),
            )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def find_existing_for_source_ref(
        self,
        user_id: uuid.UUID,
        *,
        transaction_id: uuid.UUID,
        source_type: TransactionSourceType,
        external_ref: str,
    ) -> TransactionMatch | None:
        """Return an existing match record for the same canonical transaction and external ref."""
        stmt = select(TransactionMatch).where(
            TransactionMatch.user_id == user_id,
            TransactionMatch.transaction_id == transaction_id,
            TransactionMatch.source_type == source_type,
            TransactionMatch.external_ref == external_ref,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def exists_transaction_pair(
        self,
        user_id: uuid.UUID,
        tx_a_id: uuid.UUID,
        tx_b_id: uuid.UUID,
    ) -> TransactionMatch | None:
        """Return any existing match linking ``tx_a_id`` and ``tx_b_id`` in either order."""
        stmt = select(TransactionMatch).where(
            TransactionMatch.user_id == user_id,
            or_(
                and_(
                    TransactionMatch.transaction_id == tx_a_id,
                    TransactionMatch.matched_transaction_id == tx_b_id,
                ),
                and_(
                    TransactionMatch.transaction_id == tx_b_id,
                    TransactionMatch.matched_transaction_id == tx_a_id,
                ),
            ),
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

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
        """List TransactionMatch records for ``user_id`` with optional filters."""
        filters = [TransactionMatch.user_id == user_id]
        if status is not None:
            filters.append(TransactionMatch.status == status)
        if transaction_id is not None:
            filters.append(TransactionMatch.transaction_id == transaction_id)
        if statement_id is not None:
            filters.append(TransactionMatch.statement_id == statement_id)

        count_stmt = select(func.count()).select_from(TransactionMatch).where(*filters)
        total_result = await self.session.execute(count_stmt)
        total = total_result.scalar_one() or 0

        stmt = (
            select(TransactionMatch)
            .where(*filters)
            .options(
                selectinload(TransactionMatch.transaction),
                selectinload(TransactionMatch.matched_transaction),
                selectinload(TransactionMatch.transaction_source),
            )
            .order_by(TransactionMatch.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all()), total
