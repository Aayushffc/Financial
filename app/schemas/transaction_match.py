"""Pydantic schemas for TransactionMatch evaluation, creation, and resolution."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.transaction_match import MatchStatus
from app.models.transaction_source import TransactionSourceType
from app.schemas.account import _normalize_currency


class CandidateMatchEvaluateRequest(BaseModel):
    """Input evidence evaluated against canonical transactions to prevent duplicates."""

    account_id: uuid.UUID | None = None
    amount: Decimal = Field(gt=Decimal("0"), max_digits=14, decimal_places=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    occurred_at: datetime
    merchant_name: str | None = Field(default=None, max_length=160)
    reference_number: str | None = Field(default=None, max_length=64)
    payment_method: str | None = Field(default=None, max_length=32)
    source_type: TransactionSourceType
    external_ref: str = Field(min_length=1, max_length=255)
    raw_financial_record_id: uuid.UUID | None = None
    statement_id: uuid.UUID | None = None
    raw_text: str | None = None
    window_hours: int = Field(default=48, ge=1, le=336)
    auto_attach_on_high_confidence: bool = True

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        """Normalize currency code to uppercase."""
        return _normalize_currency(value)


class TransactionMatchCreate(BaseModel):
    """Manual payload to create a suggested reconciliation match."""

    transaction_id: uuid.UUID
    matched_transaction_id: uuid.UUID | None = None
    raw_financial_record_id: uuid.UUID | None = None
    statement_id: uuid.UUID | None = None
    source_type: TransactionSourceType | None = None
    external_ref: str | None = Field(default=None, min_length=1, max_length=255)
    confidence: Decimal = Field(
        default=Decimal("0.800"),
        ge=Decimal("0"),
        le=Decimal("1"),
        max_digits=4,
        decimal_places=3,
    )
    match_rule: str = Field(default="manual_review", min_length=1, max_length=64)
    evidence: dict[str, Any] = Field(default_factory=dict)
    reason: str | None = None

    @model_validator(mode="after")
    def validate_distinct_tx(self) -> "TransactionMatchCreate":
        """Reject self-referential matches."""
        if (
            self.matched_transaction_id is not None
            and self.matched_transaction_id == self.transaction_id
        ):
            raise ValueError("matched_transaction_id cannot equal transaction_id")
        return self


class MatchDecisionRequest(BaseModel):
    """Optional explanation when confirming or rejecting a suggested match."""

    reason: str | None = None


class TransactionMatchResponse(BaseModel):
    """Serialized TransactionMatch audit and resolution record."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    transaction_id: uuid.UUID
    matched_transaction_id: uuid.UUID | None = None
    raw_financial_record_id: uuid.UUID | None = None
    statement_id: uuid.UUID | None = None
    transaction_source_id: uuid.UUID | None = None
    source_type: TransactionSourceType | None = None
    external_ref: str | None = None
    status: MatchStatus
    confidence: Decimal
    match_rule: str
    evidence: dict[str, Any]
    reason: str | None = None
    decided_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class CandidateMatchEvaluateResponse(BaseModel):
    """Outcome of matching candidate evidence against existing ledger transactions."""

    outcome: str
    match: TransactionMatchResponse | None = None
    attached_source_id: uuid.UUID | None = None
    canonical_transaction_id: uuid.UUID | None = None


class TransactionMatchListResponse(BaseModel):
    """Paginated list of TransactionMatch records."""

    items: list[TransactionMatchResponse]
    total: int
    limit: int
    offset: int
