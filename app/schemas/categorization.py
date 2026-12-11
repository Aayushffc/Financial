"""Pydantic schemas for Phase 4 Batch 3 Transaction Categorization."""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field

from app.models.transaction import (
    MealContext,
    PaymentMethod,
    TransactionDirection,
    TransactionKind,
)
from app.schemas.transaction import TransactionResponse


class CategoryDefinitionResponse(BaseModel):
    """Canonical category metadata and supported subcategories."""

    name: str
    description: str
    subcategories: list[str]
    transaction_count: int = 0


class CategoryTaxonomyResponse(BaseModel):
    """Full supported canonical category taxonomy."""

    categories: list[CategoryDefinitionResponse]
    uncategorized_transaction_count: int = 0


class TransactionCategorizeRequest(BaseModel):
    """Input payload to classify a transaction preview deterministically or via LLM."""

    merchant_name: str | None = Field(default=None, max_length=255)
    description: str = Field(default="", max_length=2000)
    amount: Decimal | None = Field(default=None, gt=Decimal("0"))
    direction: TransactionDirection | None = None
    kind: TransactionKind | None = None
    payment_method: PaymentMethod | None = None
    occurred_at: datetime | None = None
    use_llm_fallback: bool = False


class TransactionCategorizationResult(BaseModel):
    """Categorization decision with confidence score and explicit provenance."""

    category: str
    subcategory: str | None = None
    meal_context: MealContext | None = None
    confidence: Decimal
    provenance: str
    matched_rule: str | None = None
    merchant_id: uuid.UUID | None = None
    canonical_merchant_name: str | None = None
    llm_used: bool = False


class TransactionCategorizeApplyRequest(BaseModel):
    """Options when categorizing a stored Transaction in the ledger."""

    overwrite: bool = False
    use_llm_fallback: bool = False
    resolve_merchant_first: bool = True


class TransactionCategorizeApplyResponse(BaseModel):
    """Updated Transaction paired with categorization provenance."""

    transaction: TransactionResponse
    categorization: TransactionCategorizationResult


class TransactionBatchCategorizeRequest(BaseModel):
    """Parameters for batch-categorizing uncategorized user transactions."""

    limit: int = Field(default=100, ge=1, le=500)
    overwrite: bool = False
    use_llm_fallback: bool = False


class TransactionBatchCategorizeResponse(BaseModel):
    """Summary of a batch transaction categorization run."""

    scanned: int
    updated: int
    skipped: int
    uncategorized: int
    items: list[TransactionCategorizeApplyResponse]


class CategoryOverrideRequest(BaseModel):
    """Explicit user category assignment with optional merchant learning."""

    category: str = Field(min_length=1, max_length=64)
    subcategory: str | None = Field(default=None, max_length=64)
    learn_for_merchant: bool = True
