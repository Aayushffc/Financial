"""Pydantic schemas for Phase 4 Batch 1 transaction normalization."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from app.models.transaction import (
    PaymentMethod,
    TransactionDirection,
    TransactionKind,
)


class TransactionNormalizeRequest(BaseModel):
    """Raw or partially structured transaction input to standardize."""

    description: str | None = Field(default=None, max_length=2000)
    merchant_name: str | None = Field(default=None, max_length=255)
    amount: Decimal | str | int | float | None = None
    currency: str | None = Field(default=None, max_length=32)
    occurred_at: datetime | str | None = None
    direction: str | None = Field(default=None, max_length=64)
    kind: str | None = Field(default=None, max_length=64)
    payment_method: str | None = Field(default=None, max_length=64)
    reference_number: str | None = Field(default=None, max_length=64)
    raw_metadata: dict[str, Any] = Field(default_factory=dict)


class NormalizedTransactionResult(BaseModel):
    """Standardized transaction representation preserving raw description and provenance."""

    original_description: str
    normalized_description: str
    raw_merchant_name: str | None = None
    cleaned_merchant_name: str | None = None
    amount: Decimal | None = None
    currency: str
    occurred_at: datetime | None = None
    direction: TransactionDirection | None = None
    kind: TransactionKind | None = None
    payment_method: PaymentMethod | None = None
    reference_number: str | None = None
    account_hint: str | None = None
    normalization_notes: list[str] = Field(default_factory=list)


class TransactionNormalizeApplyRequest(BaseModel):
    """Options when normalizing an existing stored Transaction."""

    preserve_original_in_notes: bool = True
    update_primary_source_reference: bool = True
