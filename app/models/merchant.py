"""Merchant and MerchantAlias ORM models for canonical merchant intelligence."""

import uuid
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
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

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.transaction import Transaction
    from app.models.user import User


class Merchant(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Canonical merchant identity per user with category association and confidence."""

    __tablename__ = "merchants"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_merchants_id_user_id"),
        UniqueConstraint("user_id", "normalized_key", name="uq_merchants_user_normalized_key"),
        CheckConstraint(
            "category_confidence >= 0 AND category_confidence <= 1",
            name="merchant_category_confidence_range",
        ),
        CheckConstraint(
            "transaction_count >= 0",
            name="merchant_transaction_count_non_negative",
        ),
        Index("ix_merchants_user_canonical", "user_id", "canonical_name"),
        Index("ix_merchants_user_category", "user_id", "default_category"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    canonical_name: Mapped[str] = mapped_column(String(160), nullable=False)
    normalized_key: Mapped[str] = mapped_column(String(160), nullable=False)
    default_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    default_subcategory: Mapped[str | None] = mapped_column(String(64), nullable=True)
    category_confidence: Mapped[Decimal] = mapped_column(
        Numeric(4, 3),
        nullable=False,
        default=Decimal("0.850"),
        server_default="0.850",
    )
    is_user_confirmed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    transaction_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    user: Mapped["User"] = relationship(overlaps="aliases,transactions")
    aliases: Mapped[list["MerchantAlias"]] = relationship(
        back_populates="merchant",
        cascade="all, delete-orphan",
        overlaps="user",
    )
    transactions: Mapped[list["Transaction"]] = relationship(
        back_populates="merchant",
        overlaps="user,account,transactions",
    )


class MerchantAlias(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Maps noisy bank/UPI/card merchant strings to a canonical ``Merchant``."""

    __tablename__ = "merchant_aliases"
    __table_args__ = (
        UniqueConstraint("user_id", "normalized_alias", name="uq_merchant_aliases_user_alias"),
        ForeignKeyConstraint(
            ["merchant_id", "user_id"],
            ["merchants.id", "merchants.user_id"],
            name="fk_merchant_aliases_merchant_user",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name="merchant_alias_confidence_range",
        ),
        CheckConstraint(
            "match_count >= 1",
            name="merchant_alias_match_count_positive",
        ),
        Index("ix_merchant_aliases_user_merchant", "user_id", "merchant_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
        index=True,
    )
    raw_pattern: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_alias: Mapped[str] = mapped_column(String(255), nullable=False)
    source_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    confidence: Mapped[Decimal] = mapped_column(
        Numeric(4, 3),
        nullable=False,
        default=Decimal("0.900"),
        server_default="0.900",
    )
    match_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default="1",
    )

    user: Mapped["User"] = relationship(overlaps="aliases,merchant")
    merchant: Mapped["Merchant"] = relationship(
        back_populates="aliases",
        overlaps="user",
    )
