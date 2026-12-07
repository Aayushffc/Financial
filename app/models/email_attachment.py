"""EmailAttachment ORM model tracking email attachment metadata and hints."""

import uuid
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.raw_financial_record import RawFinancialRecord
    from app.models.user import User


class AttachmentProcessingStatus(StrEnum):
    """Processing status of an email attachment."""

    PENDING = "pending"
    DOWNLOADED = "downloaded"
    AWAITING_PASSWORD = "awaiting_password"
    PROCESSED = "processed"
    FAILED = "failed"


class EmailAttachment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Metadata and hash tracking for attachments linked to a RawFinancialRecord."""

    __tablename__ = "email_attachments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["raw_financial_record_id", "user_id"],
            ["raw_financial_records.id", "raw_financial_records.user_id"],
            name="fk_email_attachments_record_user",
            ondelete="CASCADE",
        ),
        Index(
            "uq_email_attachments_record_gmail_att",
            "raw_financial_record_id",
            "gmail_attachment_id",
            unique=True,
            postgresql_where=text("gmail_attachment_id IS NOT NULL"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    raw_financial_record_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
        index=True,
    )
    gmail_attachment_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    file_size: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default="0",
    )
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    storage_location: Mapped[str | None] = mapped_column(String(512), nullable=True)
    is_password_protected: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    password_hint: Mapped[str | None] = mapped_column(String(255), nullable=True)
    processing_status: Mapped[AttachmentProcessingStatus] = mapped_column(
        Enum(
            AttachmentProcessingStatus,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        default=AttachmentProcessingStatus.PENDING,
        server_default=AttachmentProcessingStatus.PENDING.value,
        index=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped["User"] = relationship(overlaps="attachments,raw_record")
    raw_record: Mapped["RawFinancialRecord"] = relationship(
        back_populates="attachments",
        overlaps="user",
    )
