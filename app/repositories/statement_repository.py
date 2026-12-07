"""Repository for Statement persistence, duplicate file-hash detection, and reconciliation."""

import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.statement import Statement, StatementProcessingStatus, StatementType
from app.models.transaction import Transaction, TransactionDirection
from app.models.transaction_source import TransactionSource
from app.repositories.base import BaseRepository


class StatementRepository(BaseRepository[Statement]):
    """Data-access layer for user bank and credit card statements."""

    model = Statement

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_id_for_user(
        self,
        statement_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_account: bool = True,
    ) -> Statement | None:
        """Fetch a statement scoped to ``user_id``."""
        stmt = select(Statement).where(
            Statement.id == statement_id,
            Statement.user_id == user_id,
        )
        if include_account:
            stmt = stmt.options(selectinload(Statement.account))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_user_file_hash(
        self,
        user_id: uuid.UUID,
        file_hash: str,
    ) -> Statement | None:
        """Look up an existing statement by SHA-256 ``file_hash`` for duplicate detection."""
        stmt = (
            select(Statement)
            .where(
                Statement.user_id == user_id,
                Statement.file_hash == file_hash,
            )
            .options(selectinload(Statement.account))
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        statement_type: StatementType | None = None,
        processing_status: StatementProcessingStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Statement], int]:
        """List statements owned by ``user_id`` with optional filters and pagination."""
        filters = [Statement.user_id == user_id]
        if account_id is not None:
            filters.append(Statement.account_id == account_id)
        if statement_type is not None:
            filters.append(Statement.statement_type == statement_type)
        if processing_status is not None:
            filters.append(Statement.processing_status == processing_status)

        count_stmt = select(func.count()).select_from(Statement).where(*filters)
        total_result = await self.session.execute(count_stmt)
        total = int(total_result.scalar_one() or 0)

        stmt = (
            select(Statement)
            .where(*filters)
            .options(selectinload(Statement.account))
            .order_by(Statement.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all()), total

    async def sum_statement_linked_transactions(
        self,
        statement_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> tuple[Decimal, Decimal, int]:
        """Sum canonical debits, credits, and count linked via ``TransactionSource.statement_id``."""
        subq = (
            select(TransactionSource.transaction_id)
            .where(
                TransactionSource.user_id == user_id,
                TransactionSource.statement_id == statement_id,
            )
            .distinct()
        )
        stmt = (
            select(
                Transaction.direction,
                func.coalesce(func.sum(Transaction.amount), 0),
                func.count(Transaction.id),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.id.in_(subq),
            )
            .group_by(Transaction.direction)
        )
        result = await self.session.execute(stmt)
        debits = Decimal("0.00")
        credits = Decimal("0.00")
        count = 0
        for direction, total, dir_count in result.all():
            amt = Decimal(total)
            count += int(dir_count)
            if direction == TransactionDirection.DEBIT:
                debits = amt
            elif direction == TransactionDirection.CREDIT:
                credits = amt
        return debits, credits, count

    async def sum_account_period_transactions(
        self,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        period_start: date,
        period_end: date,
    ) -> tuple[Decimal, Decimal, int]:
        """Sum canonical transactions on ``account_id`` inside ``[period_start, period_end]``."""
        start_dt = datetime.combine(period_start, time.min, tzinfo=UTC)
        end_dt = datetime.combine(period_end, time(23, 59, 59, 999999), tzinfo=UTC)
        stmt = (
            select(
                Transaction.direction,
                func.coalesce(func.sum(Transaction.amount), 0),
                func.count(Transaction.id),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.account_id == account_id,
                Transaction.occurred_at >= start_dt,
                Transaction.occurred_at <= end_dt,
            )
            .group_by(Transaction.direction)
        )
        result = await self.session.execute(stmt)
        debits = Decimal("0.00")
        credits = Decimal("0.00")
        count = 0
        for direction, total, dir_count in result.all():
            amt = Decimal(total)
            count += int(dir_count)
            if direction == TransactionDirection.DEBIT:
                debits = amt
            elif direction == TransactionDirection.CREDIT:
                credits = amt
        return debits, credits, count
