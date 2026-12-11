"""Repositories for canonical Transaction and TransactionSource persistence."""

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import case, func, or_, select
from sqlalchemy import delete as sa_delete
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

    async def category_transaction_counts(self, user_id: uuid.UUID) -> dict[str | None, int]:
        """Count all user transactions grouped by their stored category (including null)."""
        stmt = (
            select(Transaction.category, func.count(Transaction.id))
            .where(Transaction.user_id == user_id)
            .group_by(Transaction.category)
        )
        rows = (await self.session.execute(stmt)).all()
        return {category: int(count) for category, count in rows}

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
        merchant_query: str | None = None,
        status: TransactionStatus | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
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
            filters.append(func.lower(Transaction.category) == category.strip().lower())
        if merchant_query is not None and merchant_query.strip():
            term = f"%{merchant_query.strip()}%"
            filters.append(
                or_(
                    Transaction.merchant_name.ilike(term),
                    Transaction.description.ilike(term),
                )
            )
        if status is not None:
            filters.append(Transaction.status == status)
        if min_amount is not None:
            filters.append(Transaction.amount >= min_amount)
        if max_amount is not None:
            filters.append(Transaction.amount <= max_amount)
        if start_at is not None:
            filters.append(Transaction.occurred_at >= start_at)
        if end_at is not None:
            filters.append(Transaction.occurred_at <= end_at)

        count_stmt = select(func.count(Transaction.id)).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar_one()

        stmt = (
            select(Transaction)
            .where(*filters)
            .options(selectinload(Transaction.sources), selectinload(Transaction.account))
            .order_by(Transaction.occurred_at.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list((await self.session.execute(stmt)).scalars().all())
        return items, total

    async def summarize_spending(
        self,
        user_id: uuid.UUID,
        *,
        start_at: datetime,
        end_at: datetime,
        account_id: uuid.UUID | None = None,
        category: str | None = None,
        merchant_query: str | None = None,
    ) -> dict[str, object]:
        """Aggregate expenses, refunds, and income in PostgreSQL excluding transfers/card bills."""
        base_filters = [
            Transaction.user_id == user_id,
            Transaction.occurred_at >= start_at,
            Transaction.occurred_at <= end_at,
        ]
        if account_id is not None:
            base_filters.append(Transaction.account_id == account_id)
        if category is not None and category.strip():
            base_filters.append(func.lower(Transaction.category) == category.strip().lower())
        if merchant_query is not None and merchant_query.strip():
            term = f"%{merchant_query.strip()}%"
            base_filters.append(
                or_(
                    Transaction.merchant_name.ilike(term),
                    Transaction.description.ilike(term),
                )
            )

        expense_expr = case(
            (
                (Transaction.direction == TransactionDirection.DEBIT)
                & (Transaction.kind == TransactionKind.EXPENSE),
                Transaction.amount,
            ),
            else_=Decimal("0.00"),
        )
        refund_expr = case(
            (
                (Transaction.direction == TransactionDirection.CREDIT)
                & (Transaction.kind == TransactionKind.REFUND),
                Transaction.amount,
            ),
            else_=Decimal("0.00"),
        )
        income_expr = case(
            (
                (Transaction.direction == TransactionDirection.CREDIT)
                & (Transaction.kind == TransactionKind.INCOME),
                Transaction.amount,
            ),
            else_=Decimal("0.00"),
        )

        currency_stmt = (
            select(
                Transaction.currency,
                func.coalesce(func.sum(expense_expr), Decimal("0.00")).label("gross_expense"),
                func.coalesce(func.sum(refund_expr), Decimal("0.00")).label("refund_total"),
                func.coalesce(func.sum(income_expr), Decimal("0.00")).label("income_total"),
                func.count(Transaction.id).label("tx_count"),
            )
            .where(*base_filters)
            .group_by(Transaction.currency)
            .order_by(Transaction.currency.asc())
        )
        currency_rows = (await self.session.execute(currency_stmt)).all()

        category_stmt = (
            select(
                Transaction.currency,
                Transaction.category.label("category"),
                func.coalesce(func.sum(Transaction.amount), Decimal("0.00")).label("total_amount"),
                func.count(Transaction.id).label("tx_count"),
            )
            .where(
                *base_filters,
                Transaction.direction == TransactionDirection.DEBIT,
                Transaction.kind == TransactionKind.EXPENSE,
            )
            .group_by(Transaction.currency, Transaction.category)
            .order_by(func.sum(Transaction.amount).desc())
        )
        category_rows = (await self.session.execute(category_stmt)).all()

        merchant_stmt = (
            select(
                Transaction.currency,
                Transaction.merchant_name.label("merchant_name"),
                func.coalesce(func.sum(Transaction.amount), Decimal("0.00")).label("total_amount"),
                func.count(Transaction.id).label("tx_count"),
            )
            .where(
                *base_filters,
                Transaction.direction == TransactionDirection.DEBIT,
                Transaction.kind == TransactionKind.EXPENSE,
            )
            .group_by(Transaction.currency, Transaction.merchant_name)
            .order_by(func.sum(Transaction.amount).desc())
            .limit(10)
        )
        merchant_rows = (await self.session.execute(merchant_stmt)).all()

        return {
            "by_currency": [
                {
                    "currency": row.currency,
                    "gross_expense": row.gross_expense,
                    "refund_total": row.refund_total,
                    "net_expense": row.gross_expense - row.refund_total,
                    "income_total": row.income_total,
                    "transaction_count": int(row.tx_count),
                }
                for row in currency_rows
            ],
            "by_category": [
                {
                    "currency": row.currency,
                    "category": row.category or "Uncategorized",
                    "total_amount": row.total_amount,
                    "transaction_count": int(row.tx_count),
                }
                for row in category_rows
            ],
            "top_merchants": [
                {
                    "currency": row.currency,
                    "merchant_name": row.merchant_name or "Unknown Merchant",
                    "total_amount": row.total_amount,
                    "transaction_count": int(row.tx_count),
                }
                for row in merchant_rows
            ],
        }

    async def monthly_cashflow_series(
        self,
        user_id: uuid.UUID,
        *,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, object]]:
        """Aggregate monthly income, expenses, and refunds in PostgreSQL by currency."""
        month_bucket = func.date_trunc("month", Transaction.occurred_at).label("month_start")
        expense_expr = case(
            (
                (Transaction.direction == TransactionDirection.DEBIT)
                & (Transaction.kind == TransactionKind.EXPENSE),
                Transaction.amount,
            ),
            else_=Decimal("0.00"),
        )
        refund_expr = case(
            (
                (Transaction.direction == TransactionDirection.CREDIT)
                & (Transaction.kind == TransactionKind.REFUND),
                Transaction.amount,
            ),
            else_=Decimal("0.00"),
        )
        income_expr = case(
            (
                (Transaction.direction == TransactionDirection.CREDIT)
                & (Transaction.kind == TransactionKind.INCOME),
                Transaction.amount,
            ),
            else_=Decimal("0.00"),
        )
        stmt = (
            select(
                month_bucket,
                Transaction.currency,
                func.coalesce(func.sum(income_expr), Decimal("0.00")).label("income"),
                func.coalesce(func.sum(expense_expr), Decimal("0.00")).label("expenses"),
                func.coalesce(func.sum(refund_expr), Decimal("0.00")).label("refunds"),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.occurred_at >= start_at,
                Transaction.occurred_at <= end_at,
            )
            .group_by(month_bucket, Transaction.currency)
            .order_by(month_bucket.asc(), Transaction.currency.asc())
        )
        rows = (await self.session.execute(stmt)).all()
        return [
            {
                "month_start": row.month_start,
                "currency": row.currency,
                "income": row.income,
                "expenses": row.expenses,
                "refunds": row.refunds,
            }
            for row in rows
        ]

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

    async def list_unmatched_assistant_transactions_for_statement(
        self,
        user_id: uuid.UUID,
        account_id: uuid.UUID,
        *,
        start_at: datetime,
        end_at: datetime,
        represented_ids: set[uuid.UUID],
    ) -> list[Transaction]:
        """Find unconfirmed assistant entries omitted from a complete statement period."""
        assistant_source = (
            select(TransactionSource.id)
            .where(
                TransactionSource.transaction_id == Transaction.id,
                TransactionSource.user_id == user_id,
                TransactionSource.source_type == TransactionSourceType.MANUAL_NL,
            )
            .exists()
        )
        statement_source = (
            select(TransactionSource.id)
            .where(
                TransactionSource.transaction_id == Transaction.id,
                TransactionSource.user_id == user_id,
                TransactionSource.statement_id.is_not(None),
                TransactionSource.source_type.in_(
                    [
                        TransactionSourceType.BANK_STATEMENT_LINE,
                        TransactionSourceType.CARD_STATEMENT_LINE,
                    ]
                ),
            )
            .exists()
        )
        stmt = (
            select(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.account_id == account_id,
                Transaction.occurred_at >= start_at,
                Transaction.occurred_at <= end_at,
                assistant_source,
                ~statement_source,
            )
            .options(selectinload(Transaction.account))
        )
        if represented_ids:
            stmt = stmt.where(Transaction.id.not_in(represented_ids))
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
