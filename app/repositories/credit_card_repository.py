"""Repository for CreditCard persistence and billing-cycle spend queries."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.models.credit_card import CreditCard
from app.models.transaction import Transaction, TransactionDirection, TransactionKind
from app.repositories.base import BaseRepository


class CreditCardRepository(BaseRepository[CreditCard]):
    """Data-access methods for ``credit_cards``."""

    model = CreditCard

    async def get_by_id_for_user(
        self,
        card_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_account: bool = True,
    ) -> CreditCard | None:
        """Fetch a single credit card owned by ``user_id``."""
        stmt = select(CreditCard).where(
            CreditCard.id == card_id,
            CreditCard.user_id == user_id,
        )
        if include_account:
            stmt = stmt.options(selectinload(CreditCard.account))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_account_id(
        self,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_account: bool = True,
    ) -> CreditCard | None:
        """Fetch credit card configuration linked to a specific ``account_id``."""
        stmt = select(CreditCard).where(
            CreditCard.account_id == account_id,
            CreditCard.user_id == user_id,
        )
        if include_account:
            stmt = stmt.options(selectinload(CreditCard.account))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        active_only: bool = True,
        include_account: bool = True,
    ) -> list[CreditCard]:
        """List all credit cards owned by ``user_id``."""
        stmt = select(CreditCard).where(CreditCard.user_id == user_id)
        if active_only:
            stmt = stmt.where(CreditCard.is_active.is_(True))
        if include_account:
            stmt = stmt.options(selectinload(CreditCard.account))
        stmt = stmt.order_by(CreditCard.created_at.asc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def sum_cycle_activity(
        self,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        cycle_start: datetime,
        cycle_end: datetime,
    ) -> tuple[Decimal, Decimal]:
        """Return ``(total_debits, total_refunds_or_credits)`` within a billing cycle window."""
        debit_stmt = select(func.coalesce(func.sum(Transaction.amount), Decimal("0.00"))).where(
            Transaction.user_id == user_id,
            Transaction.account_id == account_id,
            Transaction.direction == TransactionDirection.DEBIT,
            Transaction.kind == TransactionKind.EXPENSE,
            Transaction.occurred_at >= cycle_start,
            Transaction.occurred_at <= cycle_end,
        )
        credit_stmt = select(func.coalesce(func.sum(Transaction.amount), Decimal("0.00"))).where(
            Transaction.user_id == user_id,
            Transaction.account_id == account_id,
            Transaction.direction == TransactionDirection.CREDIT,
            Transaction.kind.in_([TransactionKind.REFUND, TransactionKind.CARD_PAYMENT]),
            Transaction.occurred_at >= cycle_start,
            Transaction.occurred_at <= cycle_end,
        )
        debits = (await self.session.execute(debit_stmt)).scalar_one()
        credits = (await self.session.execute(credit_stmt)).scalar_one()
        return debits, credits
