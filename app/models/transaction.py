"""Canonical Transaction ORM model for the core financial ledger."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.financial_account import FinancialAccount
    from app.models.merchant import Merchant
    from app.models.transaction_source import TransactionSource
    from app.models.user import User


class TransactionDirection(StrEnum):
    """Accounting direction of money flow relative to the account."""

    DEBIT = "debit"
    CREDIT = "credit"


class TransactionKind(StrEnum):
    """Semantic classification of a canonical transaction."""

    EXPENSE = "expense"
    INCOME = "income"
    TRANSFER = "transfer"
    CARD_PAYMENT = "card_payment"
    REFUND = "refund"


class MealContext(StrEnum):
    """Time-of-day meal context inferred for food expenses."""

    BREAKFAST = "breakfast"
    LUNCH = "lunch"
    SNACK = "snack"
    DINNER = "dinner"
    LATE_NIGHT = "late_night"


class PaymentMethod(StrEnum):
    """Payment instrument used for the transaction."""

    CASH = "cash"
    UPI = "upi"
    CREDIT_CARD = "credit_card"
    DEBIT_CARD = "debit_card"
    NET_BANKING = "net_banking"
    AUTO_DEBIT = "auto_debit"
    BANK_TRANSFER = "bank_transfer"


class TransactionStatus(StrEnum):
    """Settlement and reconciliation status of a canonical transaction."""

    PENDING = "pending"
    POSTED = "posted"
    RECONCILED = "reconciled"


class Transaction(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Canonical financial transaction linked to one ``FinancialAccount``."""

    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_transactions_id_user_id"),
        ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["financial_accounts.id", "financial_accounts.user_id"],
            name="fk_transactions_account_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["merchant_id", "user_id"],
            ["merchants.id", "merchants.user_id"],
            name="fk_transactions_merchant_user",
            ondelete="SET NULL",
        ),
        CheckConstraint("amount > 0", name="amount_positive"),
        Index("ix_transactions_user_occurred", "user_id", "occurred_at"),
        Index("ix_transactions_account_occurred", "account_id", "occurred_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
        index=True,
    )
    direction: Mapped[TransactionDirection] = mapped_column(
        Enum(
            TransactionDirection,
            native_enum=False,
            length=16,
            values_callable=enum_values,
        ),
        nullable=False,
    )
    kind: Mapped[TransactionKind] = mapped_column(
        Enum(
            TransactionKind,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        index=True,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR",
        server_default="INR",
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    merchant_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    merchant_name: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    category: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    subcategory: Mapped[str | None] = mapped_column(String(64), nullable=True)
    meal_context: Mapped[MealContext | None] = mapped_column(
        Enum(
            MealContext,
            native_enum=False,
            length=24,
            values_callable=enum_values,
        ),
        nullable=True,
    )
    payment_method: Mapped[PaymentMethod] = mapped_column(
        Enum(
            PaymentMethod,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
    )
    status: Mapped[TransactionStatus] = mapped_column(
        Enum(
            TransactionStatus,
            native_enum=False,
            length=24,
            values_callable=enum_values,
        ),
        nullable=False,
        default=TransactionStatus.POSTED,
        server_default=TransactionStatus.POSTED.value,
        index=True,
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped["User"] = relationship(overlaps="account,transactions,merchant")
    account: Mapped["FinancialAccount"] = relationship(
        back_populates="transactions",
        overlaps="user,merchant,transactions",
    )
    merchant: Mapped["Merchant | None"] = relationship(
        back_populates="transactions",
        overlaps="user,account,transactions",
    )
    sources: Mapped[list["TransactionSource"]] = relationship(
        back_populates="transaction",
        cascade="all, delete-orphan",
        overlaps="user,sources",
    )
