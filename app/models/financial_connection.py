"""Financial connection ORM model for external data providers (e.g., Gmail)."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    DateTime,
    Enum,
    ForeignKey,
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
    from app.models.ingestion_job import IngestionJob
    from app.models.oauth_credential import OAuthCredential
    from app.models.raw_financial_record import RawFinancialRecord
    from app.models.user import User


class ConnectionProvider(StrEnum):
    """Supported external financial data integration providers."""

    GMAIL = "gmail"


class ConnectionStatus(StrEnum):
    """Lifecycle status of an external financial connection."""

    PENDING = "pending"
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"
    ERROR = "error"


class FinancialConnection(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """External account or data source connected by a FinSight user."""

    __tablename__ = "financial_connections"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "user_id",
            name="uq_financial_connections_id_user_id",
        ),
        UniqueConstraint(
            "user_id",
            "provider",
            "account_email",
            name="uq_financial_connections_user_provider_email",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[ConnectionProvider] = mapped_column(
        Enum(
            ConnectionProvider,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
    )
    external_account_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    account_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    status: Mapped[ConnectionStatus] = mapped_column(
        Enum(
            ConnectionStatus,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
        default=ConnectionStatus.PENDING,
        server_default=ConnectionStatus.PENDING.value,
    )
    scopes: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=list,
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    sync_cursor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped["User"] = relationship(back_populates="financial_connections")
    oauth_credential: Mapped["OAuthCredential | None"] = relationship(
        back_populates="connection",
        uselist=False,
        cascade="all, delete-orphan",
    )
    email_sync: Mapped["EmailSync | None"] = relationship(
        back_populates="connection",
        uselist=False,
        cascade="all, delete-orphan",
        overlaps="user,financial_connections",
    )
    ingestion_jobs: Mapped[list["IngestionJob"]] = relationship(
        back_populates="connection",
        cascade="all, delete-orphan",
        overlaps="user,financial_connections",
    )
    raw_records: Mapped[list["RawFinancialRecord"]] = relationship(
        back_populates="connection",
        cascade="all, delete-orphan",
        overlaps="user,financial_connections",
    )
