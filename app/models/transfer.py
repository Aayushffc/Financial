"""Transfer ORM model pairing outgoing and incoming transactions between owned accounts."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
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
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_values

if TYPE_CHECKING:
    from app.models.financial_account import FinancialAccount
    from app.models.transaction import Transaction
    from app.models.user import User


class TransferType(StrEnum):
    """Semantic category of internal fund movement."""

    SELF_TRANSFER = "self_transfer"
    CARD_BILL_PAYMENT = "card_bill_payment"
    CASH_WITHDRAWAL = "cash_withdrawal"
    CASH_DEPOSIT = "cash_deposit"


class TransferStatus(StrEnum):
    """Lifecycle status of an internal transfer."""

    COMPLETED = "completed"
    REVERSED = "reversed"


class Transfer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Paired internal transfer linking an outgoing debit leg and incoming credit leg."""

    __tablename__ = "transfers"
    __table_args__ = (
        UniqueConstraint("outgoing_transaction_id", name="uq_transfers_outgoing_tx"),
        UniqueConstraint("incoming_transaction_id", name="uq_transfers_incoming_tx"),
        UniqueConstraint(
            "reversal_outgoing_transaction_id",
            name="uq_transfers_reversal_outgoing_tx",
        ),
        UniqueConstraint(
            "reversal_incoming_transaction_id",
            name="uq_transfers_reversal_incoming_tx",
        ),
        ForeignKeyConstraint(
            ["from_account_id", "user_id"],
            ["financial_accounts.id", "financial_accounts.user_id"],
            name="fk_transfers_from_account_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["to_account_id", "user_id"],
            ["financial_accounts.id", "financial_accounts.user_id"],
            name="fk_transfers_to_account_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["outgoing_transaction_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_transfers_outgoing_tx_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["incoming_transaction_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_transfers_incoming_tx_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["reversal_outgoing_transaction_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_transfers_rev_outgoing_tx_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["reversal_incoming_transaction_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_transfers_rev_incoming_tx_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint("from_account_id <> to_account_id", name="transfer_distinct_accounts"),
        CheckConstraint(
            "outgoing_transaction_id <> incoming_transaction_id",
            name="transfer_distinct_transactions",
        ),
        CheckConstraint("amount > 0", name="transfer_amount_positive"),
        Index("ix_transfers_user_occurred", "user_id", "occurred_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    from_account_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    to_account_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    outgoing_transaction_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    incoming_transaction_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    transfer_type: Mapped[TransferType] = mapped_column(
        Enum(
            TransferType,
            native_enum=False,
            length=32,
            values_callable=enum_values,
        ),
        nullable=False,
    )
    status: Mapped[TransferStatus] = mapped_column(
        Enum(
            TransferStatus,
            native_enum=False,
            length=24,
            values_callable=enum_values,
        ),
        nullable=False,
        default=TransferStatus.COMPLETED,
        server_default=TransferStatus.COMPLETED.value,
        index=True,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR",
        server_default="INR",
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reversal_outgoing_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
    )
    reversal_incoming_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
    )

    user: Mapped["User"] = relationship(
        overlaps=(
            "from_account,to_account,outgoing_transaction,incoming_transaction,"
            "reversal_outgoing_transaction,reversal_incoming_transaction"
        )
    )
    from_account: Mapped["FinancialAccount"] = relationship(
        foreign_keys=[from_account_id],
        overlaps=(
            "user,to_account,outgoing_transaction,incoming_transaction,"
            "reversal_outgoing_transaction,reversal_incoming_transaction"
        ),
    )
    to_account: Mapped["FinancialAccount"] = relationship(
        foreign_keys=[to_account_id],
        overlaps=(
            "user,from_account,outgoing_transaction,incoming_transaction,"
            "reversal_outgoing_transaction,reversal_incoming_transaction"
        ),
    )
    outgoing_transaction: Mapped["Transaction"] = relationship(
        foreign_keys=[outgoing_transaction_id],
        overlaps=(
            "user,from_account,to_account,incoming_transaction,"
            "reversal_outgoing_transaction,reversal_incoming_transaction"
        ),
    )
    incoming_transaction: Mapped["Transaction"] = relationship(
        foreign_keys=[incoming_transaction_id],
        overlaps=(
            "user,from_account,to_account,outgoing_transaction,"
            "reversal_outgoing_transaction,reversal_incoming_transaction"
        ),
    )
    reversal_outgoing_transaction: Mapped["Transaction | None"] = relationship(
        foreign_keys=[reversal_outgoing_transaction_id],
        overlaps=(
            "user,from_account,to_account,outgoing_transaction,"
            "incoming_transaction,reversal_incoming_transaction"
        ),
    )
    reversal_incoming_transaction: Mapped["Transaction | None"] = relationship(
        foreign_keys=[reversal_incoming_transaction_id],
        overlaps=(
            "user,from_account,to_account,outgoing_transaction,"
            "incoming_transaction,reversal_outgoing_transaction"
        ),
    )
