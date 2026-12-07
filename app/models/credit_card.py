"""CreditCard ORM model storing card limits and billing cycle rules (no PAN/CVV)."""

import uuid
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Numeric,
    SmallInteger,
    String,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.financial_account import FinancialAccount
    from app.models.user import User


class CardNetwork(StrEnum):
    """Supported credit card payment networks."""

    VISA = "visa"
    MASTERCARD = "mastercard"
    RUPAY = "rupay"
    AMEX = "amex"
    DINERS = "diners"
    OTHER = "other"


class CreditCard(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """1:1 credit card extension for a ``FinancialAccount`` with ``account_type='credit_card'``."""

    __tablename__ = "credit_cards"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["financial_accounts.id", "financial_accounts.user_id"],
            name="fk_credit_cards_account_user",
            ondelete="CASCADE",
        ),
        CheckConstraint("credit_limit > 0", name="credit_limit_positive"),
        CheckConstraint(
            "statement_day >= 1 AND statement_day <= 31",
            name="statement_day_valid",
        ),
        CheckConstraint(
            "payment_due_day >= 1 AND payment_due_day <= 31",
            name="payment_due_day_valid",
        ),
        CheckConstraint(
            "grace_period_days IS NULL OR grace_period_days >= 0",
            name="grace_period_non_negative",
        ),
        CheckConstraint(
            "last_four_digits ~ '^[0-9]{4}$'",
            name="last_four_digits_format",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        unique=True,
        nullable=False,
    )
    card_network: Mapped[CardNetwork] = mapped_column(
        Enum(
            CardNetwork,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        default=CardNetwork.OTHER,
        server_default=CardNetwork.OTHER.value,
    )
    last_four_digits: Mapped[str] = mapped_column(String(4), nullable=False, index=True)
    credit_limit: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    statement_day: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    payment_due_day: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    grace_period_days: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    user: Mapped["User"] = relationship(overlaps="account,credit_card")
    account: Mapped["FinancialAccount"] = relationship(
        back_populates="credit_card",
        overlaps="user",
    )
