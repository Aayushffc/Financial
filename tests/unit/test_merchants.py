"""Unit tests for Phase 4 Batch 2 merchant identification, alias resolution, and scoring."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.models.merchant import Merchant, MerchantAlias
from app.models.user import User
from app.schemas.merchant import MerchantResolveRequest
from app.services.merchant_service import (
    MerchantService,
    _match_builtin_catalog,
    normalize_merchant_key,
)


class _DummySession:
    async def flush(self) -> None:
        return None


class _InMemoryMerchantStore:
    def __init__(self) -> None:
        self.merchants: dict[uuid.UUID, Merchant] = {}
        self.aliases: dict[uuid.UUID, MerchantAlias] = {}


def _stamp(obj: Any) -> Any:
    now = datetime.now(UTC)
    if getattr(obj, "id", None) is None:
        obj.id = uuid.uuid4()
    if getattr(obj, "created_at", None) is None:
        obj.created_at = now
    obj.updated_at = now
    return obj


class _MemMerchantRepo:
    def __init__(self, store: _InMemoryMerchantStore) -> None:
        self.store = store

    async def add(self, merchant: Merchant) -> Merchant:
        _stamp(merchant)
        self.store.merchants[merchant.id] = merchant
        return merchant

    async def flush(self) -> None:
        return None

    async def get_by_normalized_key(
        self,
        user_id: uuid.UUID,
        normalized_key: str,
        *,
        include_aliases: bool = True,
    ) -> Merchant | None:
        _ = include_aliases
        for m in self.store.merchants.values():
            if m.user_id == user_id and m.normalized_key == normalized_key:
                m.aliases = [a for a in self.store.aliases.values() if a.merchant_id == m.id]
                return m
        return None

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        search: str | None = None,
        category: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Merchant], int]:
        _ = search, category
        rows = [m for m in self.store.merchants.values() if m.user_id == user_id]
        for m in rows:
            m.aliases = [a for a in self.store.aliases.values() if a.merchant_id == m.id]
        return rows[offset : offset + limit], len(rows)


class _MemAliasRepo:
    def __init__(self, store: _InMemoryMerchantStore) -> None:
        self.store = store

    async def add(self, alias: MerchantAlias) -> MerchantAlias:
        _stamp(alias)
        self.store.aliases[alias.id] = alias
        return alias

    async def flush(self) -> None:
        return None

    async def get_by_normalized_alias(
        self,
        user_id: uuid.UUID,
        normalized_alias: str,
    ) -> MerchantAlias | None:
        for a in self.store.aliases.values():
            if a.user_id == user_id and a.normalized_alias == normalized_alias:
                a.merchant = self.store.merchants[a.merchant_id]
                a.merchant.aliases = [
                    al for al in self.store.aliases.values() if al.merchant_id == a.merchant_id
                ]
                return a
        return None


class TestMerchantCatalogAndKeys:
    """Validate merchant key normalization and built-in catalog resolution."""

    def test_normalize_merchant_key_and_catalog_match(self) -> None:
        assert normalize_merchant_key("AMZN MKTP IN*R8492A") == "amznmktpinr8492a"

        hit = _match_builtin_catalog("Amazon", "AMZN MKTP IN*R8492A")
        assert hit is not None
        entry, score, source = hit
        assert entry.canonical_name == "Amazon"
        assert entry.default_category == "Shopping"
        assert source == "catalog_exact"
        assert score >= Decimal("0.900")

        swiggy = _match_builtin_catalog("Swiggy", "UPI/DR/123456789012/SWIGGY/HDFC")
        assert swiggy is not None
        assert swiggy[0].default_category == "Food and dining"


@pytest.mark.asyncio
async def test_merchant_resolution_learns_alias_and_boosts_confidence() -> None:
    user = User(
        id=uuid.uuid4(),
        email="merch@example.com",
        full_name="Merchant User",
        is_active=True,
    )
    store = _InMemoryMerchantStore()
    svc = MerchantService(_DummySession())  # type: ignore[arg-type]
    fake_m_repo: Any = _MemMerchantRepo(store)
    fake_a_repo: Any = _MemAliasRepo(store)
    svc.merchant_repo = fake_m_repo
    svc.alias_repo = fake_a_repo

    # First resolution via built-in catalog creates canonical Amazon + learns noisy alias
    first = await svc.resolve_merchant(
        user,
        MerchantResolveRequest(
            raw_merchant_name="AMZN MKTP IN*R8492A",
            source_type="card_statement_line",
            auto_create=True,
        ),
    )
    assert first.canonical_name == "Amazon"
    assert first.suggested_category == "Shopping"
    assert first.suggested_subcategory == "E-Commerce"
    assert first.match_source == "catalog_exact"
    assert first.alias_created is True
    assert first.confidence == Decimal("0.920")

    # Second resolution with the same noisy string hits learned user_alias at higher confidence
    second = await svc.resolve_merchant(
        user,
        MerchantResolveRequest(
            raw_merchant_name="AMZN MKTP IN*R8492A",
            increment_usage=True,
        ),
    )
    assert second.merchant_id == first.merchant_id
    assert second.match_source == "user_alias"
    assert second.alias_created is False
    assert second.confidence == Decimal("0.970")
    assert second.merchant is not None
    assert second.merchant.transaction_count == 1

    # Unknown neighborhood merchant falls back cleanly with 0.700 confidence
    unknown = await svc.resolve_merchant(
        user,
        MerchantResolveRequest(raw_merchant_name="GREEN LEAF BAKERY #04"),
    )
    assert unknown.canonical_name == "Green Leaf Bakery"
    assert unknown.match_source == "normalized_new"
    assert unknown.confidence == Decimal("0.700")
