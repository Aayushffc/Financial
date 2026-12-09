"""Pydantic schemas for canonical Transactions and TransactionSource provenance."""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.financial_account import AccountType
from app.models.transaction import (
    MealContext,
    PaymentMethod,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.transaction_source import TransactionSourceType
from app.schemas.account import _normalize_currency


class TransactionSourceCreate(BaseModel):
    """Payload to attach a provenance record to a canonical Transaction."""

    source_type: TransactionSourceType
    external_ref: str = Field(min_length=1, max_length=255)
    raw_financial_record_id: uuid.UUID | None = None
    statement_id: uuid.UUID | None = None
    is_primary: bool = False
    raw_text: str | None = None
    extracted_amount: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    extracted_currency: str | None = Field(default=None, min_length=3, max_length=3)
    extracted_at: datetime | None = None
    extracted_payment_method: str | None = Field(default=None, max_length=32)
    extracted_account_hint: str | None = Field(default=None, max_length=64)
    reference_number: str | None = Field(default=None, max_length=64)
    confidence: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        le=Decimal("1"),
        max_digits=4,
        decimal_places=3,
    )

    @field_validator("extracted_currency")
    @classmethod
    def validate_extracted_currency(cls, value: str | None) -> str | None:
        """Normalize optional extracted currency code."""
        if value is None:
            return None
        return _normalize_currency(value)


class TransactionSourceResponse(BaseModel):
    """Serialized provenance record linked to a Transaction."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    transaction_id: uuid.UUID
    raw_financial_record_id: uuid.UUID | None = None
    statement_id: uuid.UUID | None = None
    source_type: TransactionSourceType
    external_ref: str
    is_primary: bool
    raw_text: str | None = None
    extracted_amount: Decimal | None = None
    extracted_currency: str | None = None
    extracted_at: datetime | None = None
    extracted_payment_method: str | None = None
    extracted_account_hint: str | None = None
    reference_number: str | None = None
    confidence: Decimal | None = None
    created_at: datetime
    updated_at: datetime


class TransactionAccountSummary(BaseModel):
    """Lightweight account summary embedded on Transaction responses."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    account_type: AccountType
    currency: str


class TransactionCreate(BaseModel):
    """Payload to record a canonical financial Transaction and its initial source."""

    account_id: uuid.UUID
    direction: TransactionDirection
    kind: TransactionKind
    amount: Decimal = Field(gt=Decimal("0"), max_digits=14, decimal_places=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    occurred_at: datetime
    merchant_name: str | None = Field(default=None, max_length=160)
    description: str = ""
    category: str | None = Field(default=None, max_length=64)
    subcategory: str | None = Field(default=None, max_length=64)
    meal_context: MealContext | None = None
    payment_method: PaymentMethod
    status: TransactionStatus = TransactionStatus.POSTED
    notes: str | None = None
    source: TransactionSourceCreate | None = None
    adjust_account_balance: bool | None = None

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        """Ensure currency is a valid 3-letter uppercase ISO code."""
        return _normalize_currency(value)


class RawRecordTransactionCreate(BaseModel):
    """Reviewed transaction details to promote one extracted raw record."""

    account_id: uuid.UUID
    direction: TransactionDirection
    kind: TransactionKind
    amount: Decimal = Field(gt=Decimal("0"), max_digits=14, decimal_places=2)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    occurred_at: datetime | None = None
    merchant_name: str | None = Field(default=None, max_length=160)
    description: str | None = None
    category: str | None = Field(default=None, max_length=64)
    subcategory: str | None = Field(default=None, max_length=64)
    meal_context: MealContext | None = None
    payment_method: PaymentMethod
    status: TransactionStatus = TransactionStatus.POSTED
    notes: str | None = None
    confirm_potential_duplicates: bool = False

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str | None) -> str | None:
        """Normalize an optional currency override."""
        if value is None:
            return None
        return _normalize_currency(value)


class TransactionUpdate(BaseModel):
    """Partial update payload for a canonical Transaction."""

    account_id: uuid.UUID | None = None
    direction: TransactionDirection | None = None
    kind: TransactionKind | None = None
    amount: Decimal | None = Field(default=None, gt=Decimal("0"), max_digits=14, decimal_places=2)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    occurred_at: datetime | None = None
    merchant_id: uuid.UUID | None = None
    merchant_name: str | None = Field(default=None, max_length=160)
    description: str | None = None
    category: str | None = Field(default=None, max_length=64)
    subcategory: str | None = Field(default=None, max_length=64)
    meal_context: MealContext | None = None
    payment_method: PaymentMethod | None = None
    status: TransactionStatus | None = None
    notes: str | None = None

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str | None) -> str | None:
        """Normalize optional currency code updates."""
        if value is None:
            return None
        return _normalize_currency(value)


class TransactionResponse(BaseModel):
    """Serialized canonical Transaction with account metadata and provenance sources."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    account_id: uuid.UUID
    direction: TransactionDirection
    kind: TransactionKind
    amount: Decimal
    currency: str
    occurred_at: datetime
    merchant_id: uuid.UUID | None = None
    merchant_name: str | None = None
    description: str
    category: str | None = None
    subcategory: str | None = None
    meal_context: MealContext | None = None
    payment_method: PaymentMethod
    status: TransactionStatus
    notes: str | None = None
    created_at: datetime
    updated_at: datetime
    account: TransactionAccountSummary | None = None
    sources: list[TransactionSourceResponse] = Field(default_factory=list)


class TransactionCreateResponse(BaseModel):
    """Response returned when creating (or idempotently replaying) a Transaction."""

    transaction: TransactionResponse
    created: bool
    potential_duplicate_ids: list[uuid.UUID] = Field(default_factory=list)


class TransactionListResponse(BaseModel):
    """Paginated list of canonical Transactions."""

    items: list[TransactionResponse]
    total: int
    limit: int
    offset: int


class RawRecordBatchPromoteRequest(BaseModel):
    """Parameters for bulk-promoting extracted Gmail records into ledger transactions."""

    limit: int = Field(default=200, ge=1, le=500)
    default_account_id: uuid.UUID | None = None
    fallback_to_single_active_account: bool = True
    confirm_potential_duplicates: bool = False
    auto_categorize: bool = True
    use_llm_fallback: bool = False


class UnmatchedRawRecordSummary(BaseModel):
    """Extracted record skipped during batch promotion for human review."""

    record_id: uuid.UUID
    subject: str
    received_at: datetime
    account_hint: str | None = None
    amount: Decimal | None = None
    reason: str


class RawRecordBatchPromoteResponse(BaseModel):
    """Summary of bulk promotion from extracted Gmail records to canonical transactions."""

    scanned: int
    promoted: int
    skipped_existing: int
    needs_account_review: int
    duplicates_flagged: int
    skipped_incomplete: int
    transactions: list[TransactionResponse] = Field(default_factory=list)
    unmatched_records: list[UnmatchedRawRecordSummary] = Field(default_factory=list)
