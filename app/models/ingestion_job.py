"""IngestionJob ORM model tracking sync and import job execution lifecycle."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.email_sync import EmailSync
    from app.models.financial_connection import FinancialConnection
    from app.models.raw_financial_record import RawFinancialRecord
    from app.models.user import User


class IngestionJobType(StrEnum):
    """Kind of ingestion operation executed by a job."""

    INITIAL_SYNC = "initial_sync"
    INCREMENTAL_SYNC = "incremental_sync"
    MANUAL_SYNC = "manual_sync"
    STATEMENT_UPLOAD = "statement_upload"
    RETRY_FAILED = "retry_failed"


class IngestionJobStatus(StrEnum):
    """Execution status of an ingestion job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL_SUCCESS = "partial_success"
    FAILED = "failed"


class IngestionJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Audit and checkpoint record for each Gmail sync or ingestion run."""

    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_ingestion_jobs_id_user_id"),
        ForeignKeyConstraint(
            ["connection_id", "user_id"],
            ["financial_connections.id", "financial_connections.user_id"],
            name="fk_ingestion_jobs_connection_user",
            ondelete="CASCADE",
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
    email_sync_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("email_syncs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    job_type: Mapped[IngestionJobType] = mapped_column(
        Enum(
            IngestionJobType,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        index=True,
    )
    status: Mapped[IngestionJobStatus] = mapped_column(
        Enum(
            IngestionJobStatus,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        default=IngestionJobStatus.PENDING,
        server_default=IngestionJobStatus.PENDING.value,
        index=True,
    )
    search_query: Mapped[str | None] = mapped_column(Text, nullable=True)
    cursor_before: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cursor_after: Mapped[str | None] = mapped_column(String(64), nullable=True)
    page_token_checkpoint: Mapped[str | None] = mapped_column(String(255), nullable=True)
    use_default_query: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
    auto_process: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
    use_llm_fallback: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    messages_discovered: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    messages_processed: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    messages_skipped: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    messages_failed: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    retry_count: Mapped[int] = mapped_column(
        SmallInteger,
        nullable=False,
        default=0,
        server_default="0",
    )
    max_retries: Mapped[int] = mapped_column(
        SmallInteger,
        nullable=False,
        default=3,
        server_default="3",
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_details: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=True,
    )

    user: Mapped["User"] = relationship(overlaps="connection,ingestion_jobs")
    connection: Mapped["FinancialConnection | None"] = relationship(
        back_populates="ingestion_jobs",
        overlaps="user",
    )
    email_sync: Mapped["EmailSync | None"] = relationship(
        back_populates="ingestion_jobs",
    )
    raw_records: Mapped[list["RawFinancialRecord"]] = relationship(
        back_populates="ingestion_job",
    )
