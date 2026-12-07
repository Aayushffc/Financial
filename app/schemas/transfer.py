"""Pydantic schemas for internal account Transfers and card bill settlements."""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.transfer import TransferStatus, TransferType
from app.schemas.account import _normalize_currency
from app.schemas.transaction import TransactionAccountSummary


class TransferCreate(BaseModel):
    """Payload to record a paired transfer between two accounts owned by the user."""

    from_account_id: uuid.UUID
    to_account_id: uuid.UUID
    transfer_type: TransferType | None = None
    amount: Decimal = Field(gt=Decimal("0"), max_digits=14, decimal_places=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    occurred_at: datetime
    notes: str | None = None
    outgoing_transaction_id: uuid.UUID | None = None
    incoming_transaction_id: uuid.UUID | None = None

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        """Normalize transfer currency to uppercase ISO-4217."""
        return _normalize_currency(value)

    @model_validator(mode="after")
    def validate_accounts_and_legs(self) -> "TransferCreate":
        """Enforce distinct accounts and all-or-nothing explicit leg pairing."""
        if self.from_account_id == self.to_account_id:
            raise ValueError("from_account_id and to_account_id must be distinct")
        has_out = self.outgoing_transaction_id is not None
        has_in = self.incoming_transaction_id is not None
        if has_out != has_in:
            raise ValueError(
                "Provide both outgoing_transaction_id and incoming_transaction_id, or neither"
            )
        if (
            self.outgoing_transaction_id is not None
            and self.outgoing_transaction_id == self.incoming_transaction_id
        ):
            raise ValueError("outgoing_transaction_id and incoming_transaction_id must differ")
        return self


class TransferReverseRequest(BaseModel):
    """Optional overrides when reversing an internal transfer."""

    reversed_at: datetime | None = None
    notes: str | None = None


class TransferResponse(BaseModel):
    """Serialized Transfer with paired leg IDs and optional account summaries."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    from_account_id: uuid.UUID
    to_account_id: uuid.UUID
    outgoing_transaction_id: uuid.UUID
    incoming_transaction_id: uuid.UUID
    transfer_type: TransferType
    status: TransferStatus
    amount: Decimal
    currency: str
    occurred_at: datetime
    notes: str | None = None
    reversed_at: datetime | None = None
    reversal_outgoing_transaction_id: uuid.UUID | None = None
    reversal_incoming_transaction_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    from_account: TransactionAccountSummary | None = None
    to_account: TransactionAccountSummary | None = None


class TransferListResponse(BaseModel):
    """Paginated list of user Transfers."""

    items: list[TransferResponse]
    total: int
    limit: int
    offset: int
