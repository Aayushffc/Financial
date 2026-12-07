"""Repositories for canonical Transaction and TransactionSource persistence."""

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import selectinload

from app.models.transaction import (
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_source import TransactionSource, TransactionSourceType
from app.repositories.base import BaseRepository


class TransactionRepository(BaseRepository[Transaction]):
    """Data-access methods for canonical ``transactions``."""

    model = Transaction

    async def get_by_id_for_user(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_sources: bool = True,
        include_account: bool = True,
    ) -> Transaction | None:
        """Fetch a single canonical transaction belonging to ``user_id``."""
        stmt = select(Transaction).where(
            Transaction.id == transaction_id,
            Transaction.user_id == user_id,
        )
        if include_sources:
            stmt = stmt.options(selectinload(Transaction.sources))
        if include_account:
            stmt = stmt.options(selectinload(Transaction.account))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        kind: TransactionKind | None = None,
        direction: TransactionDirection | None = None,
        category: str | None = None,
        status: TransactionStatus | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Transaction], int]:
        """List canonical transactions with filtering and pagination."""
        filters = [Transaction.user_id == user_id]
        if account_id is not None:
            filters.append(Transaction.account_id == account_id)
        if kind is not None:
            filters.append(Transaction.kind == kind)
        if direction is not None:
            filters.append(Transaction.direction == direction)
        if category is not None:
            filters.append(Transaction.category == category)
        if status is not None:
            filters.append(Transaction.status == status)
        if start_at is not None:
            filters.append(Transaction.occurred_at >= start_at)
        if end_at is not None:
            filters.append(Transaction.occurred_at <= end_at)

        count_stmt = select(func.count(Transaction.id)).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar_one()

        stmt = (
            select(Transaction)
            .where(*filters)
            .options(selectinload(Transaction.sources))
            .order_by(Transaction.occurred_at.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list((await self.session.execute(stmt)).scalars().all())
        return items, total

    async def find_duplicate_candidates(
        self,
        user_id: uuid.UUID,
        *,
        amount: Decimal,
        occurred_at: datetime,
        window_hours: int = 48,
        account_id: uuid.UUID | None = None,
    ) -> list[Transaction]:
        """Find existing transactions matching amount within ``±window_hours``."""
        delta = timedelta(hours=window_hours)
        stmt = (
            select(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.amount == amount,
                Transaction.occurred_at >= occurred_at - delta,
                Transaction.occurred_at <= occurred_at + delta,
            )
            .options(selectinload(Transaction.sources))
            .order_by(Transaction.occurred_at.desc())
        )
        if account_id is not None:
            stmt = stmt.where(Transaction.account_id == account_id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def delete_by_id_direct(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> None:
        """Delete a Transaction row directly via SQL without ORM orphan cascades."""
        existing = await self.get_by_id_for_user(
            transaction_id,
            user_id,
            include_sources=False,
            include_account=False,
        )
        if existing is not None:
            self.session.expunge(existing)
        await self.session.execute(
            sa_delete(Transaction).where(
                Transaction.id == transaction_id,
                Transaction.user_id == user_id,
            )
        )
        await self.session.flush()


class TransactionSourceRepository(BaseRepository[TransactionSource]):
    """Data-access methods for ``transaction_sources``."""

    model = TransactionSource

    async def get_by_user_source_ref(
        self,
        user_id: uuid.UUID,
        *,
        source_type: TransactionSourceType,
        external_ref: str,
    ) -> TransactionSource | None:
        """Look up an existing source record for idempotent normalization."""
        stmt = select(TransactionSource).where(
            TransactionSource.user_id == user_id,
            TransactionSource.source_type == source_type,
            TransactionSource.external_ref == external_ref,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_transaction(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> list[TransactionSource]:
        """List all evidence sources attached to a canonical transaction."""
        stmt = (
            select(TransactionSource)
            .where(
                TransactionSource.transaction_id == transaction_id,
                TransactionSource.user_id == user_id,
            )
            .order_by(TransactionSource.is_primary.desc(), TransactionSource.created_at.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def reparent_sources(
        self,
        user_id: uuid.UUID,
        *,
        from_transaction_id: uuid.UUID,
        to_transaction_id: uuid.UUID,
    ) -> None:
        """Move all provenance sources from one transaction to another via SQL update."""
        stmt = (
            sa_update(TransactionSource)
            .where(
                TransactionSource.user_id == user_id,
                TransactionSource.transaction_id == from_transaction_id,
            )
            .values(transaction_id=to_transaction_id, is_primary=False)
            .execution_options(synchronize_session="fetch")
        )
        await self.session.execute(stmt)
        await self.session.flush()
