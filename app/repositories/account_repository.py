"""Repository for FinancialAccount persistence and asset/liability aggregation."""

import uuid
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.models.financial_account import AccountType, FinancialAccount
from app.repositories.base import BaseRepository


class FinancialAccountRepository(BaseRepository[FinancialAccount]):
    """Data-access methods for ``financial_accounts``."""

    model = FinancialAccount

    async def get_by_id_for_user(
        self,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_card: bool = False,
    ) -> FinancialAccount | None:
        """Fetch a single account owned by ``user_id``."""
        stmt = select(FinancialAccount).where(
            FinancialAccount.id == account_id,
            FinancialAccount.user_id == user_id,
        )
        if include_card:
            stmt = stmt.options(selectinload(FinancialAccount.credit_card))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        account_type: AccountType | None = None,
        active_only: bool = True,
        include_card: bool = False,
    ) -> list[FinancialAccount]:
        """List financial accounts belonging to ``user_id``."""
        stmt = select(FinancialAccount).where(FinancialAccount.user_id == user_id)
        if account_type is not None:
            stmt = stmt.where(FinancialAccount.account_type == account_type)
        if active_only:
            stmt = stmt.where(FinancialAccount.is_active.is_(True))
        if include_card:
            stmt = stmt.options(selectinload(FinancialAccount.credit_card))
        stmt = stmt.order_by(FinancialAccount.created_at.asc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def sum_balances_by_type(
        self,
        user_id: uuid.UUID,
        *,
        active_only: bool = True,
    ) -> dict[AccountType, Decimal]:
        """Sum balances grouped by ``account_type`` without mixing assets and liabilities."""
        stmt = (
            select(
                FinancialAccount.account_type,
                func.coalesce(func.sum(FinancialAccount.current_balance), Decimal("0.00")),
            )
            .where(FinancialAccount.user_id == user_id)
            .group_by(FinancialAccount.account_type)
        )
        if active_only:
            stmt = stmt.where(FinancialAccount.is_active.is_(True))
        rows = (await self.session.execute(stmt)).all()
        return {acc_type: total for acc_type, total in rows}
