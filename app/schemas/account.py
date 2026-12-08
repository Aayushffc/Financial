"""Pydantic schemas for FinancialAccount CRUD and separated asset/liability summaries."""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.credit_card import CardNetwork
from app.models.financial_account import AccountType


def _normalize_currency(value: str) -> str:
    """Normalize a 3-letter ISO currency code to uppercase."""
    normalized = value.strip().upper()
    if len(normalized) != 3 or not normalized.isalpha():
        raise ValueError("currency must be a 3-letter alphabetic ISO code")
    return normalized


class CreditCardBrief(BaseModel):
    """Lightweight credit card summary embedded on FinancialAccount responses."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    card_network: CardNetwork
    last_four_digits: str
    credit_limit: Decimal
    statement_day: int
    payment_due_day: int
    grace_period_days: int | None = None
    is_active: bool


class FinancialAccountCreate(BaseModel):
    """Payload to create a user FinancialAccount."""

    name: str = Field(min_length=1, max_length=120)
    account_type: AccountType
    institution: str | None = Field(default=None, max_length=120)
    masked_number: str | None = Field(default=None, max_length=16)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    current_balance: Decimal = Field(
        default=Decimal("0.00"),
        max_digits=14,
        decimal_places=2,
    )
    balance_as_of: datetime | None = None
    is_active: bool = True

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        """Ensure currency is a valid 3-letter uppercase code."""
        return _normalize_currency(value)


class FinancialAccountUpdate(BaseModel):
    """Partial update payload for an existing FinancialAccount."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    institution: str | None = Field(default=None, max_length=120)
    masked_number: str | None = Field(default=None, max_length=16)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    current_balance: Decimal | None = Field(
        default=None,
        max_digits=14,
        decimal_places=2,
    )
    balance_as_of: datetime | None = None
    is_active: bool | None = None

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str | None) -> str | None:
        """Normalize optional currency code updates."""
        if value is None:
            return None
        return _normalize_currency(value)


class FinancialAccountResponse(BaseModel):
    """Serialized FinancialAccount with optional 1:1 credit card metadata."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    account_type: AccountType
    institution: str | None = None
    masked_number: str | None = None
    currency: str
    current_balance: Decimal
    balance_as_of: datetime | None = None
    is_active: bool
    created_at: datetime
    updated_at: datetime
    credit_card: CreditCardBrief | None = None


class FinancialAccountListResponse(BaseModel):
    """List wrapper for FinancialAccount responses."""

    items: list[FinancialAccountResponse]
    total: int


class AccountBalanceSummaryResponse(BaseModel):
    """Aggregated user balance summary keeping liquid assets separate from card debt."""

    liquid_assets_by_type: dict[str, Decimal]
    total_liquid_assets: Decimal
    credit_card_outstanding: Decimal
    total_credit_limit: Decimal
    total_available_credit: Decimal
    net_position: Decimal
    active_account_count: int


class DiscoveredAccountHint(BaseModel):
    """Account or credit card hint discovered from ingested email extraction payloads."""

    account_hint: str
    suggested_account_type: AccountType
    suggested_name: str
    suggested_institution: str | None = None
    suggested_currency: str = "INR"
    record_count: int
    sample_subjects: list[str] = Field(default_factory=list)
    latest_received_at: datetime | None = None
    latest_available_balance: Decimal | None = None
    already_linked: bool = False
    matched_account_id: uuid.UUID | None = None
    matched_account_name: str | None = None


class DiscoveredAccountHintsResponse(BaseModel):
    """Grouped account/card candidates discovered from synced email records."""

    items: list[DiscoveredAccountHint]
    total: int
    unlinked_count: int
