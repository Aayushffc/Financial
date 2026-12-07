"""Repositories for Merchant entities and MerchantAlias resolution lookups."""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.merchant import Merchant, MerchantAlias
from app.models.transaction import Transaction
from app.repositories.base import BaseRepository


class MerchantRepository(BaseRepository[Merchant]):
    """Data-access layer for canonical user ``Merchant`` records."""

    model = Merchant

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_id_for_user(
        self,
        merchant_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_aliases: bool = True,
    ) -> Merchant | None:
        """Fetch a Merchant scoped to ``user_id``."""
        stmt = select(Merchant).where(
            Merchant.id == merchant_id,
            Merchant.user_id == user_id,
        )
        if include_aliases:
            stmt = stmt.options(selectinload(Merchant.aliases))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_normalized_key(
        self,
        user_id: uuid.UUID,
        normalized_key: str,
        *,
        include_aliases: bool = True,
    ) -> Merchant | None:
        """Look up a user's canonical Merchant by normalized key."""
        stmt = select(Merchant).where(
            Merchant.user_id == user_id,
            Merchant.normalized_key == normalized_key,
        )
        if include_aliases:
            stmt = stmt.options(selectinload(Merchant.aliases))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        search: str | None = None,
        category: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Merchant], int]:
        """List Merchants owned by ``user_id`` with optional name search or category filter."""
        filters = [Merchant.user_id == user_id]
        if search is not None and search.strip():
            filters.append(Merchant.canonical_name.ilike(f"%{search.strip()}%"))
        if category is not None and category.strip():
            filters.append(Merchant.default_category == category.strip())

        count_stmt = select(func.count()).select_from(Merchant).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar_one() or 0

        stmt = (
            select(Merchant)
            .where(*filters)
            .options(selectinload(Merchant.aliases))
            .order_by(Merchant.transaction_count.desc(), Merchant.canonical_name.asc())
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all()), total

    async def reassign_transactions(
        self,
        user_id: uuid.UUID,
        *,
        from_merchant_id: uuid.UUID,
        to_merchant_id: uuid.UUID,
        to_canonical_name: str,
    ) -> None:
        """Re-point transactions when merging one merchant entity into another."""
        stmt = (
            update(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.merchant_id == from_merchant_id,
            )
            .values(
                merchant_id=to_merchant_id,
                merchant_name=to_canonical_name,
            )
        )
        await self.session.execute(stmt)


class MerchantAliasRepository(BaseRepository[MerchantAlias]):
    """Data-access layer for ``MerchantAlias`` pattern mappings."""

    model = MerchantAlias

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_normalized_alias(
        self,
        user_id: uuid.UUID,
        normalized_alias: str,
    ) -> MerchantAlias | None:
        """Look up an alias mapping for ``user_id`` along with its canonical ``Merchant``."""
        stmt = (
            select(MerchantAlias)
            .where(
                MerchantAlias.user_id == user_id,
                MerchantAlias.normalized_alias == normalized_alias,
            )
            .options(
                selectinload(MerchantAlias.merchant).selectinload(Merchant.aliases),
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_merchant(
        self,
        merchant_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> list[MerchantAlias]:
        """List all aliases belonging to a merchant owned by ``user_id``."""
        stmt = (
            select(MerchantAlias)
            .where(
                MerchantAlias.user_id == user_id,
                MerchantAlias.merchant_id == merchant_id,
            )
            .order_by(MerchantAlias.match_count.desc(), MerchantAlias.created_at.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())
