"""TransactionMatch ORM model tracking candidate matches and reconciliation decisions."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values
from app.models.transaction_source import TransactionSourceType

if TYPE_CHECKING:
    from app.models.raw_financial_record import RawFinancialRecord
    from app.models.statement import Statement
    from app.models.transaction import Transaction
    from app.models.transaction_source import TransactionSource
    from app.models.user import User


class MatchStatus(StrEnum):
    """Resolution state of a candidate match between financial evidence and a transaction."""

    SUGGESTED = "suggested"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    AUTO_CONFIRMED = "auto_confirmed"


class TransactionMatch(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Records reconciliation candidates, matching confidence/evidence, and resolutions."""

    __tablename__ = "transaction_matches"
    __table_args__ = (
        ForeignKeyConstraint(
            ["transaction_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_transaction_matches_tx_user",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["matched_transaction_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_transaction_matches_matched_tx_user",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["raw_financial_record_id", "user_id"],
            ["raw_financial_records.id", "raw_financial_records.user_id"],
            name="fk_transaction_matches_raw_record_user",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["statement_id", "user_id"],
            ["statements.id", "statements.user_id"],
            name="fk_transaction_matches_statement_user",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["transaction_source_id", "user_id"],
            ["transaction_sources.id", "transaction_sources.user_id"],
            name="fk_transaction_matches_source_user",
            ondelete="SET NULL",
        ),
        CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name="match_confidence_range",
        ),
        CheckConstraint(
            "matched_transaction_id IS NULL OR matched_transaction_id <> transaction_id",
            name="match_distinct_transactions",
        ),
        Index("ix_transaction_matches_user_status", "user_id", "status"),
        Index("ix_transaction_matches_user_tx", "user_id", "transaction_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
        index=True,
    )
    matched_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    raw_financial_record_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    statement_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    transaction_source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    source_type: Mapped[TransactionSourceType | None] = mapped_column(
        Enum(
            TransactionSourceType,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=True,
    )
    external_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[MatchStatus] = mapped_column(
        Enum(
            MatchStatus,
            native_enum=False,
            length=24,
            values_callable=enum_values,
        ),
        nullable=False,
        default=MatchStatus.SUGGESTED,
        server_default=MatchStatus.SUGGESTED.value,
        index=True,
    )
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3), nullable=False)
    match_rule: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=dict,
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped["User"] = relationship(
        overlaps="transaction,matched_transaction,raw_record,statement,transaction_source"
    )
    transaction: Mapped["Transaction"] = relationship(
        foreign_keys=[transaction_id],
        overlaps="user,matched_transaction,raw_record,statement,transaction_source",
    )
    matched_transaction: Mapped["Transaction | None"] = relationship(
        foreign_keys=[matched_transaction_id],
        overlaps="user,transaction,raw_record,statement,transaction_source",
    )
    raw_record: Mapped["RawFinancialRecord | None"] = relationship(
        overlaps="user,transaction,matched_transaction,statement,transaction_source",
    )
    statement: Mapped["Statement | None"] = relationship(
        overlaps="user,transaction,matched_transaction,raw_record,transaction_source",
    )
    transaction_source: Mapped["TransactionSource | None"] = relationship(
        overlaps="user,transaction,matched_transaction,raw_record,statement",
    )
