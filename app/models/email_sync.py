"""EmailSync ORM model tracking 1:1 per-connection Gmail synchronization state."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.financial_connection import FinancialConnection
    from app.models.ingestion_job import IngestionJob
    from app.models.user import User


class EmailSync(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Permanent 1:1 Gmail synchronization cursor and lookback configuration per connection."""

    __tablename__ = "email_syncs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["connection_id", "user_id"],
            ["financial_connections.id", "financial_connections.user_id"],
            name="fk_email_syncs_connection_user",
            ondelete="CASCADE",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        unique=True,
        nullable=False,
    )
    last_history_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sync_query: Mapped[str | None] = mapped_column(Text, nullable=True)
    initial_sync_lookback_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=365,
        server_default="365",
    )
    initial_sync_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    user: Mapped["User"] = relationship(overlaps="connection,email_sync")
    connection: Mapped["FinancialConnection"] = relationship(
        back_populates="email_sync",
        overlaps="user",
    )
    ingestion_jobs: Mapped[list["IngestionJob"]] = relationship(
        back_populates="email_sync",
    )
