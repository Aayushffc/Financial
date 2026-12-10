"""Statement ORM model representing uploaded bank and credit card statements."""

import uuid
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.financial_account import FinancialAccount
    from app.models.ingestion_job import IngestionJob
    from app.models.transaction_source import TransactionSource
    from app.models.user import User


class StatementType(StrEnum):
    """Kind of financial statement document."""

    BANK = "bank"
    CREDIT_CARD = "credit_card"


class StatementProcessingStatus(StrEnum):
    """Ingestion and parsing lifecycle status of a statement document."""

    UPLOADED = "uploaded"
    PROCESSING = "processing"
    COMPLETED = "completed"
    PARTIAL_SUCCESS = "partial_success"
    FAILED = "failed"


class Statement(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Uploaded bank or credit card statement used as evidence for reconciliation."""

    __tablename__ = "statements"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_statements_id_user_id"),
        UniqueConstraint("user_id", "file_hash", name="uq_statements_user_file_hash"),
        ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["financial_accounts.id", "financial_accounts.user_id"],
            name="fk_statements_account_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["ingestion_job_id", "user_id"],
            ["ingestion_jobs.id", "ingestion_jobs.user_id"],
            name="fk_statements_ingestion_job_user",
            ondelete="SET NULL",
        ),
        CheckConstraint(
            "statement_period_start IS NULL OR statement_period_end IS NULL "
            "OR statement_period_end >= statement_period_start",
            name="statement_period_valid",
        ),
        CheckConstraint(
            "total_debits IS NULL OR total_debits >= 0",
            name="statement_debits_non_negative",
        ),
        CheckConstraint(
            "total_credits IS NULL OR total_credits >= 0",
            name="statement_credits_non_negative",
        ),
        Index("ix_statements_user_account", "user_id", "account_id"),
        Index("ix_statements_user_status", "user_id", "processing_status"),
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
    statement_type: Mapped[StatementType] = mapped_column(
        Enum(
            StatementType,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_location: Mapped[str | None] = mapped_column(String(512), nullable=True)
    statement_period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    statement_period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    opening_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    closing_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    total_debits: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    total_credits: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    minimum_due: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    processing_status: Mapped[StatementProcessingStatus] = mapped_column(
        Enum(
            StatementProcessingStatus,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        default=StatementProcessingStatus.UPLOADED,
        server_default=StatementProcessingStatus.UPLOADED.value,
        index=True,
    )
    ingestion_job_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )

    user: Mapped["User"] = relationship(overlaps="account,ingestion_job,sources")
    account: Mapped["FinancialAccount"] = relationship(
        back_populates="statements",
        overlaps="user,ingestion_job,sources",
    )
    ingestion_job: Mapped["IngestionJob | None"] = relationship(
        overlaps="user,account,sources,statements"
    )
    sources: Mapped[list["TransactionSource"]] = relationship(
        back_populates="statement",
        overlaps="user,account,ingestion_job,sources",
    )
