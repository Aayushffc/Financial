"""TransactionSource ORM model linking canonical transactions to raw provenance."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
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
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.raw_financial_record import RawFinancialRecord
    from app.models.statement import Statement
    from app.models.transaction import Transaction
    from app.models.user import User


class TransactionSourceType(StrEnum):
    """Channel that produced a transaction evidence record."""

    GMAIL_EMAIL = "gmail_email"
    BANK_STATEMENT_LINE = "bank_statement_line"
    CARD_STATEMENT_LINE = "card_statement_line"
    MANUAL_NL = "manual_nl"
    MANUAL_FORM = "manual_form"
    CSV_IMPORT = "csv_import"


class TransactionSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Provenance record connecting raw ingestion data to one canonical ``Transaction``."""

    __tablename__ = "transaction_sources"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_transaction_sources_id_user_id"),
        UniqueConstraint(
            "user_id",
            "source_type",
            "external_ref",
            name="uq_transaction_sources_user_source_ref",
        ),
        ForeignKeyConstraint(
            ["transaction_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_transaction_sources_tx_user",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["raw_financial_record_id", "user_id"],
            ["raw_financial_records.id", "raw_financial_records.user_id"],
            name="fk_transaction_sources_raw_record_user",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["statement_id", "user_id"],
            ["statements.id", "statements.user_id"],
            name="fk_transaction_sources_statement_user",
            ondelete="SET NULL",
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="confidence_range",
        ),
        Index("ix_transaction_sources_user_ref", "user_id", "reference_number"),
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
    source_type: Mapped[TransactionSourceType] = mapped_column(
        Enum(
            TransactionSourceType,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        index=True,
    )
    external_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    is_primary: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    extracted_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    extracted_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    extracted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    extracted_payment_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    extracted_account_hint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reference_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)

    user: Mapped["User"] = relationship(overlaps="sources,transaction,raw_record,statement")
    transaction: Mapped["Transaction"] = relationship(
        back_populates="sources",
        overlaps="user,raw_record,statement,sources",
    )
    raw_record: Mapped["RawFinancialRecord | None"] = relationship(
        overlaps="user,transaction,sources,statement",
    )
    statement: Mapped["Statement | None"] = relationship(
        back_populates="sources",
        overlaps="user,transaction,raw_record,sources",
    )
