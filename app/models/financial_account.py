"""FinancialAccount ORM model representing bank, cash, wallet, and credit card accounts."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.credit_card import CreditCard
    from app.models.statement import Statement
    from app.models.transaction import Transaction
    from app.models.user import User


class AccountType(StrEnum):
    """Supported financial account categories."""

    BANK = "bank"
    CASH = "cash"
    CREDIT_CARD = "credit_card"
    WALLET = "wallet"


class FinancialAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Unified account container keeping liquid assets and card liabilities distinct."""

    __tablename__ = "financial_accounts"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_financial_accounts_id_user_id"),
        Index("ix_financial_accounts_user_type", "user_id", "account_type"),
        Index("ix_financial_accounts_user_active", "user_id", "is_active"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    account_type: Mapped[AccountType] = mapped_column(
        Enum(
            AccountType,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
    )
    institution: Mapped[str | None] = mapped_column(String(120), nullable=True)
    masked_number: Mapped[str | None] = mapped_column(String(16), nullable=True)
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR",
        server_default="INR",
    )
    current_balance: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default="0.00",
    )
    balance_as_of: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    user: Mapped["User"] = relationship(overlaps="credit_card,transactions")
    credit_card: Mapped["CreditCard | None"] = relationship(
        back_populates="account",
        uselist=False,
        cascade="all, delete-orphan",
        overlaps="user",
    )
    transactions: Mapped[list["Transaction"]] = relationship(
        back_populates="account",
        overlaps="user",
    )
    statements: Mapped[list["Statement"]] = relationship(
        back_populates="account",
        overlaps="user,sources",
    )
