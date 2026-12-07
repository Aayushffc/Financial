"""Pydantic schemas for Phase 4 Batch 2 Merchant Intelligence."""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class MerchantAliasCreate(BaseModel):
    """Payload to attach a raw pattern alias to a canonical Merchant."""

    raw_pattern: str = Field(min_length=1, max_length=255)
    source_type: str | None = Field(default="manual", max_length=32)
    confidence: Decimal = Field(
        default=Decimal("0.950"),
        ge=Decimal("0"),
        le=Decimal("1"),
        max_digits=4,
        decimal_places=3,
    )


class MerchantAliasResponse(BaseModel):
    """Serialized MerchantAlias record."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    merchant_id: uuid.UUID
    raw_pattern: str
    normalized_alias: str
    source_type: str | None = None
    confidence: Decimal
    match_count: int
    created_at: datetime
    updated_at: datetime


class MerchantCreate(BaseModel):
    """Payload to create a canonical Merchant and optional initial aliases."""

    canonical_name: str = Field(min_length=1, max_length=160)
    default_category: str | None = Field(default=None, max_length=64)
    default_subcategory: str | None = Field(default=None, max_length=64)
    category_confidence: Decimal = Field(
        default=Decimal("0.900"),
        ge=Decimal("0"),
        le=Decimal("1"),
        max_digits=4,
        decimal_places=3,
    )
    is_user_confirmed: bool = True
    aliases: list[str] = Field(default_factory=list)


class MerchantUpdate(BaseModel):
    """Partial update payload for a canonical Merchant."""

    canonical_name: str | None = Field(default=None, min_length=1, max_length=160)
    default_category: str | None = Field(default=None, max_length=64)
    default_subcategory: str | None = Field(default=None, max_length=64)
    category_confidence: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        le=Decimal("1"),
        max_digits=4,
        decimal_places=3,
    )
    is_user_confirmed: bool | None = None


class MerchantResponse(BaseModel):
    """Serialized canonical Merchant identity with category and learned aliases."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    canonical_name: str
    normalized_key: str
    default_category: str | None = None
    default_subcategory: str | None = None
    category_confidence: Decimal
    is_user_confirmed: bool
    transaction_count: int
    created_at: datetime
    updated_at: datetime
    aliases: list[MerchantAliasResponse] = Field(default_factory=list)


class MerchantListResponse(BaseModel):
    """Paginated list of canonical Merchants."""

    items: list[MerchantResponse]
    total: int
    limit: int
    offset: int


class MerchantResolveRequest(BaseModel):
    """Input text/hint to identify and resolve a canonical Merchant."""

    raw_merchant_name: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    source_type: str | None = Field(default=None, max_length=32)
    auto_create: bool = True
    increment_usage: bool = False


class MerchantResolutionResponse(BaseModel):
    """Result of resolving noisy merchant text into a canonical Merchant identity."""

    merchant: MerchantResponse | None = None
    merchant_id: uuid.UUID | None = None
    canonical_name: str | None = None
    raw_input: str | None = None
    cleaned_name: str | None = None
    normalized_key: str | None = None
    suggested_category: str | None = None
    suggested_subcategory: str | None = None
    confidence: Decimal
    match_source: str
    alias_created: bool = False


class MerchantMergeRequest(BaseModel):
    """Merge a duplicate Merchant entity into a target canonical Merchant."""

    source_merchant_id: uuid.UUID
