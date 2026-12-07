"""Repository for paired Transfer records between user-owned accounts."""

import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.transfer import Transfer, TransferStatus, TransferType
from app.repositories.base import BaseRepository


class TransferRepository(BaseRepository[Transfer]):
    """Data-access layer for internal fund transfers and credit card bill settlements."""

    model = Transfer

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_id_for_user(
        self,
        transfer_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_details: bool = True,
    ) -> Transfer | None:
        """Fetch a Transfer scoped to ``user_id``."""
        stmt = select(Transfer).where(
            Transfer.id == transfer_id,
            Transfer.user_id == user_id,
        )
        if include_details:
            stmt = stmt.options(
                selectinload(Transfer.from_account),
                selectinload(Transfer.to_account),
                selectinload(Transfer.outgoing_transaction),
                selectinload(Transfer.incoming_transaction),
            )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_linked_transaction(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> Transfer | None:
        """Check if a transaction is already paired in any transfer for ``user_id``."""
        stmt = select(Transfer).where(
            Transfer.user_id == user_id,
            or_(
                Transfer.outgoing_transaction_id == transaction_id,
                Transfer.incoming_transaction_id == transaction_id,
                Transfer.reversal_outgoing_transaction_id == transaction_id,
                Transfer.reversal_incoming_transaction_id == transaction_id,
            ),
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        transfer_type: TransferType | None = None,
        status: TransferStatus | None = None,
        account_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Transfer], int]:
        """List transfers owned by ``user_id`` with optional filters and pagination."""
        filters = [Transfer.user_id == user_id]
        if transfer_type is not None:
            filters.append(Transfer.transfer_type == transfer_type)
        if status is not None:
            filters.append(Transfer.status == status)
        if account_id is not None:
            filters.append(
                or_(
                    Transfer.from_account_id == account_id,
                    Transfer.to_account_id == account_id,
                )
            )

        count_stmt = select(func.count()).select_from(Transfer).where(*filters)
        total_result = await self.session.execute(count_stmt)
        total = int(total_result.scalar_one() or 0)

        stmt = (
            select(Transfer)
            .where(*filters)
            .options(
                selectinload(Transfer.from_account),
                selectinload(Transfer.to_account),
                selectinload(Transfer.outgoing_transaction),
                selectinload(Transfer.incoming_transaction),
            )
            .order_by(Transfer.occurred_at.desc(), Transfer.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all()), total
