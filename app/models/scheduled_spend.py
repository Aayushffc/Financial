"""ScheduledSpend ORM model for detected and manual recurring transactions."""

import uuid
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values
from app.models.transaction import TransactionDirection

if TYPE_CHECKING:
    from app.models.financial_account import FinancialAccount
    from app.models.merchant import Merchant
    from app.models.user import User


class RecurrenceFrequency(StrEnum):
    """Supported recurrence intervals for recurring financial rules."""

    ONE_TIME = "one_time"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    YEARLY = "yearly"


class RecurringPatternKind(StrEnum):
    """Semantic classification of a recurring income or expense obligation."""

    SUBSCRIPTION = "subscription"
    RENT = "rent"
    SALARY = "salary"
    EMI = "emi"
    UTILITY = "utility"
    OTHER = "other"


class ScheduledSpend(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Tracks detected or user-configured recurring inflows, bills, EMIs, and subscriptions."""

    __tablename__ = "scheduled_spends"
    __table_args__ = (
        UniqueConstraint("user_id", "pattern_key", name="uq_scheduled_spends_user_pattern_key"),
        ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["financial_accounts.id", "financial_accounts.user_id"],
            name="fk_scheduled_spends_account_user",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["merchant_id", "user_id"],
            ["merchants.id", "merchants.user_id"],
            name="fk_scheduled_spends_merchant_user",
            ondelete="SET NULL",
        ),
        CheckConstraint("expected_amount > 0", name="scheduled_expected_amount_positive"),
        CheckConstraint("amount_tolerance_pct >= 0", name="scheduled_tolerance_non_negative"),
        CheckConstraint("occurrence_count >= 0", name="scheduled_occurrence_count_non_negative"),
        CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name="scheduled_confidence_range",
        ),
        Index("ix_scheduled_spends_user_due", "user_id", "next_due_date"),
        Index("ix_scheduled_spends_user_active", "user_id", "is_active"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    merchant_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(140), nullable=False)
    pattern_key: Mapped[str] = mapped_column(String(180), nullable=False)
    pattern_kind: Mapped[RecurringPatternKind] = mapped_column(
        Enum(
            RecurringPatternKind,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        default=RecurringPatternKind.OTHER,
        server_default=RecurringPatternKind.OTHER.value,
    )
    direction: Mapped[TransactionDirection] = mapped_column(
        Enum(
            TransactionDirection,
            native_enum=False,
            length=16,
            values_callable=enum_values,
        ),
        nullable=False,
        default=TransactionDirection.DEBIT,
        server_default=TransactionDirection.DEBIT.value,
    )
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    amount_tolerance_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2),
        nullable=False,
        default=Decimal("10.00"),
        server_default="10.00",
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR",
        server_default="INR",
    )
    frequency: Mapped[RecurrenceFrequency] = mapped_column(
        Enum(
            RecurrenceFrequency,
            native_enum=False,
            length=24,
            values_callable=enum_values,
        ),
        nullable=False,
    )
    last_occurred_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    next_due_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    occurrence_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    confidence: Mapped[Decimal] = mapped_column(
        Numeric(4, 3),
        nullable=False,
        default=Decimal("0.850"),
        server_default="0.850",
    )
    auto_pay: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    is_detected: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    user: Mapped["User"] = relationship(overlaps="account,merchant")
    account: Mapped["FinancialAccount | None"] = relationship(overlaps="user,merchant")
    merchant: Mapped["Merchant | None"] = relationship(overlaps="user,account")
