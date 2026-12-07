"""Pydantic schemas for recurring transaction detection, ScheduledSpend CRUD, and forecasting."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.scheduled_spend import RecurrenceFrequency, RecurringPatternKind
from app.models.transaction import TransactionDirection
from app.schemas.account import _normalize_currency


class ScheduledSpendCreate(BaseModel):
    """Payload to manually register a recurring spend or expected income rule."""

    name: str = Field(min_length=1, max_length=140)
    account_id: uuid.UUID | None = None
    merchant_id: uuid.UUID | None = None
    pattern_kind: RecurringPatternKind = RecurringPatternKind.OTHER
    direction: TransactionDirection = TransactionDirection.DEBIT
    category: str = Field(min_length=1, max_length=64)
    expected_amount: Decimal = Field(gt=Decimal("0"), max_digits=14, decimal_places=2)
    amount_tolerance_pct: Decimal = Field(
        default=Decimal("10.00"),
        ge=Decimal("0"),
        le=Decimal("100"),
        max_digits=5,
        decimal_places=2,
    )
    currency: str = Field(default="INR", min_length=3, max_length=3)
    frequency: RecurrenceFrequency
    last_occurred_on: date | None = None
    next_due_date: date
    auto_pay: bool = False
    is_active: bool = True

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        """Normalize currency code to uppercase ISO-4217."""
        return _normalize_currency(value)


class ScheduledSpendUpdate(BaseModel):
    """Partial update payload for a ScheduledSpend rule."""

    name: str | None = Field(default=None, min_length=1, max_length=140)
    account_id: uuid.UUID | None = None
    pattern_kind: RecurringPatternKind | None = None
    direction: TransactionDirection | None = None
    category: str | None = Field(default=None, min_length=1, max_length=64)
    expected_amount: Decimal | None = Field(
        default=None,
        gt=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )
    amount_tolerance_pct: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        le=Decimal("100"),
        max_digits=5,
        decimal_places=2,
    )
    frequency: RecurrenceFrequency | None = None
    next_due_date: date | None = None
    auto_pay: bool | None = None
    is_active: bool | None = None


class ScheduledSpendResponse(BaseModel):
    """Serialized recurring transaction rule."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    account_id: uuid.UUID | None = None
    merchant_id: uuid.UUID | None = None
    name: str
    pattern_key: str
    pattern_kind: RecurringPatternKind
    direction: TransactionDirection
    category: str
    expected_amount: Decimal
    amount_tolerance_pct: Decimal
    currency: str
    frequency: RecurrenceFrequency
    last_occurred_on: date | None = None
    next_due_date: date
    occurrence_count: int
    confidence: Decimal
    auto_pay: bool
    is_detected: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime


class ScheduledSpendListResponse(BaseModel):
    """Paginated list of ScheduledSpend rules."""

    items: list[ScheduledSpendResponse]
    total: int
    limit: int
    offset: int


class RecurringDetectionRequest(BaseModel):
    """Options for scanning historical transactions to detect recurring activity."""

    account_id: uuid.UUID | None = None
    min_occurrences: int = Field(default=2, ge=2, le=12)
    as_of: date | None = None
    persist: bool = True


class DetectedRecurringPattern(BaseModel):
    """Detected recurring financial pattern prior to or paired with ScheduledSpend."""

    name: str
    pattern_key: str
    pattern_kind: RecurringPatternKind
    direction: TransactionDirection
    category: str
    expected_amount: Decimal
    currency: str
    frequency: RecurrenceFrequency
    occurrence_count: int
    last_occurred_on: date
    next_due_date: date
    confidence: Decimal
    auto_pay: bool
    merchant_id: uuid.UUID | None = None
    account_id: uuid.UUID | None = None
    scheduled_spend_id: uuid.UUID | None = None


class RecurringDetectionResponse(BaseModel):
    """Summary of recurring pattern detection over historical transactions."""

    scanned_transactions: int
    patterns_detected: int
    created_rules: int
    updated_rules: int
    patterns: list[DetectedRecurringPattern]


class ExpectedRecurringTransaction(BaseModel):
    """Projected upcoming financial event derived from active ScheduledSpend rules."""

    scheduled_spend_id: uuid.UUID
    name: str
    pattern_kind: RecurringPatternKind
    direction: TransactionDirection
    category: str
    expected_amount: Decimal
    currency: str
    expected_date: date
    frequency: RecurrenceFrequency
    auto_pay: bool
    confidence: Decimal


class RecurringForecastResponse(BaseModel):
    """Projected recurring inflows, outflows, and net cashflow over a horizon window."""

    as_of: date
    horizon_end: date
    total_expected_inflows: Decimal
    total_expected_outflows: Decimal
    net_projected_cashflow: Decimal
    items: list[ExpectedRecurringTransaction]
