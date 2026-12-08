"""RawFinancialRecord ORM model storing original ingested emails and source data."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.email_attachment import EmailAttachment
    from app.models.financial_connection import FinancialConnection
    from app.models.ingestion_job import IngestionJob
    from app.models.user import User


class RawSourceType(StrEnum):
    """Ingestion channel that produced a raw financial record."""

    GMAIL = "gmail"
    PDF_STATEMENT = "pdf_statement"
    CSV_STATEMENT = "csv_statement"
    MANUAL_NL = "manual_nl"


class EmailClassification(StrEnum):
    """Financial email category assigned during ingestion classification."""

    UNCLASSIFIED = "unclassified"
    BANK_ALERT = "bank_alert"
    CARD_ALERT = "card_alert"
    UPI_ALERT = "upi_alert"
    STATEMENT = "statement"
    BILL_REMINDER = "bill_reminder"
    SALARY = "salary"
    REFUND = "refund"
    ORDER_RECEIPT = "order_receipt"
    OTHER = "other"
    IGNORED = "ignored"


class RecordProcessingStatus(StrEnum):
    """Lifecycle stage of a raw financial record in the ingestion pipeline."""

    FETCHED = "fetched"
    CLASSIFIED = "classified"
    EXTRACTED = "extracted"
    LINKED = "linked"
    IGNORED = "ignored"
    FAILED = "failed"


class RawFinancialRecord(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Durable raw source record for ingested emails and financial documents."""

    __tablename__ = "raw_financial_records"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "user_id",
            name="uq_raw_financial_records_id_user_id",
        ),
        ForeignKeyConstraint(
            ["connection_id", "user_id"],
            ["financial_connections.id", "financial_connections.user_id"],
            name="fk_raw_records_connection_user",
            ondelete="CASCADE",
        ),
        Index(
            "uq_raw_records_conn_source_id",
            "connection_id",
            "source_type",
            "source_record_id",
            unique=True,
            postgresql_where=text("connection_id IS NOT NULL"),
        ),
        Index(
            "uq_raw_records_user_source_id_no_conn",
            "user_id",
            "source_type",
            "source_record_id",
            unique=True,
            postgresql_where=text("connection_id IS NULL"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    ingestion_job_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("ingestion_jobs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    source_type: Mapped[RawSourceType] = mapped_column(
        Enum(
            RawSourceType,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        default=RawSourceType.GMAIL,
        server_default=RawSourceType.GMAIL.value,
        index=True,
    )
    source_record_id: Mapped[str] = mapped_column(String(255), nullable=False)
    gmail_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    gmail_thread_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    history_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sender: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    sender_email: Mapped[str | None] = mapped_column(String(320), nullable=True, index=True)
    subject: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_headers: Mapped[dict[str, str]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=dict,
    )
    label_ids: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=list,
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    is_redacted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    retained_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    classification: Mapped[EmailClassification] = mapped_column(
        Enum(
            EmailClassification,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        default=EmailClassification.UNCLASSIFIED,
        server_default=EmailClassification.UNCLASSIFIED.value,
        index=True,
    )
    classification_confidence: Mapped[Decimal | None] = mapped_column(
        Numeric(4, 3),
        nullable=True,
    )
    classification_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    extracted_payload: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=True,
    )
    processing_status: Mapped[RecordProcessingStatus] = mapped_column(
        Enum(
            RecordProcessingStatus,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        default=RecordProcessingStatus.FETCHED,
        server_default=RecordProcessingStatus.FETCHED.value,
        index=True,
    )
    retry_count: Mapped[int] = mapped_column(
        SmallInteger,
        nullable=False,
        default=0,
        server_default="0",
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped["User"] = relationship(overlaps="connection,raw_records")
    connection: Mapped["FinancialConnection | None"] = relationship(
        back_populates="raw_records",
        overlaps="user",
    )
    ingestion_job: Mapped["IngestionJob | None"] = relationship(back_populates="raw_records")
    attachments: Mapped[list["EmailAttachment"]] = relationship(
        back_populates="raw_record",
        cascade="all, delete-orphan",
        overlaps="user",
    )
