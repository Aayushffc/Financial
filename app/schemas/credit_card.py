"""Pydantic schemas for CreditCard management and billing-cycle summaries."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.credit_card import CardNetwork
from app.schemas.account import _normalize_currency


class CreditCardAccountInfo(BaseModel):
    """Linked FinancialAccount summary attached to a CreditCard response."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    institution: str | None = None
    currency: str
    current_balance: Decimal
    balance_as_of: datetime | None = None
    is_active: bool


class CreditCardCreate(BaseModel):
    """Payload to attach a CreditCard to an existing or newly created account."""

    account_id: uuid.UUID | None = None
    account_name: str | None = Field(default=None, min_length=1, max_length=120)
    institution: str | None = Field(default=None, max_length=120)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    current_balance: Decimal = Field(
        default=Decimal("0.00"),
        max_digits=14,
        decimal_places=2,
    )
    card_network: CardNetwork = CardNetwork.OTHER
    last_four_digits: str = Field(pattern=r"^[0-9]{4}$")
    credit_limit: Decimal = Field(gt=Decimal("0"), max_digits=14, decimal_places=2)
    statement_day: int = Field(ge=1, le=31)
    payment_due_day: int = Field(ge=1, le=31)
    grace_period_days: int | None = Field(default=None, ge=0, le=90)
    is_active: bool = True

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        """Ensure currency is a valid 3-letter uppercase ISO code."""
        return _normalize_currency(value)

    @model_validator(mode="after")
    def validate_account_target(self) -> "CreditCardCreate":
        """Require either an existing account_id or an account_name to provision one."""
        if self.account_id is None and self.account_name is None:
            raise ValueError("Provide either account_id or account_name")
        if self.account_id is not None and self.account_name is not None:
            raise ValueError("Provide either account_id or account_name, not both")
        return self


class CreditCardUpdate(BaseModel):
    """Partial update payload for CreditCard metadata and cycle rules."""

    card_network: CardNetwork | None = None
    last_four_digits: str | None = Field(default=None, pattern=r"^[0-9]{4}$")
    credit_limit: Decimal | None = Field(
        default=None,
        gt=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )
    statement_day: int | None = Field(default=None, ge=1, le=31)
    payment_due_day: int | None = Field(default=None, ge=1, le=31)
    grace_period_days: int | None = Field(default=None, ge=0, le=90)
    is_active: bool | None = None


class CreditCardResponse(BaseModel):
    """Serialized CreditCard with linked FinancialAccount details."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    account_id: uuid.UUID
    card_network: CardNetwork
    last_four_digits: str
    credit_limit: Decimal
    statement_day: int
    payment_due_day: int
    grace_period_days: int | None = None
    is_active: bool
    created_at: datetime
    updated_at: datetime
    account: CreditCardAccountInfo | None = None


class CreditCardListResponse(BaseModel):
    """List wrapper for CreditCard responses."""

    items: list[CreditCardResponse]
    total: int


class CreditCardCycleSummaryResponse(BaseModel):
    """Current billing cycle window, unbilled spend, due date, and utilization."""

    credit_card: CreditCardResponse
    as_of: date
    cycle_start: datetime
    cycle_end: datetime
    next_statement_date: date
    next_due_date: date
    cycle_debits: Decimal
    cycle_credits: Decimal
    net_cycle_spend: Decimal
    current_outstanding: Decimal
    available_credit: Decimal
    utilization_percent: Decimal
