"""API tests for Phase 4 Batch 3 category taxonomy, classification, batch, and overrides."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.categories import get_categorization_service
from app.api.v1.endpoints.transactions import get_categorization_service_for_tx
from app.main import app
from app.models.merchant import Merchant, MerchantAlias
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.user import User
from app.services.transaction_categorization_service import TransactionCategorizationService


class _FakeSession:
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None


def _stamp(entity: Any) -> Any:
    now = datetime.now(UTC)
    if getattr(entity, "id", None) is None:
        entity.id = uuid.uuid4()
    if getattr(entity, "created_at", None) is None:
        entity.created_at = now
    entity.updated_at = now
    return entity


class _CatStore:
    def __init__(self) -> None:
        self.transactions: dict[uuid.UUID, Transaction] = {}
        self.merchants: dict[uuid.UUID, Merchant] = {}
        self.aliases: dict[uuid.UUID, MerchantAlias] = {}


class _FakeTxRepo:
    def __init__(self, store: _CatStore) -> None:
        self.store = store

    async def get_by_id_for_user(
        self,
        transaction_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_sources: bool = True,
        include_account: bool = True,
    ) -> Transaction | None:
        _ = include_sources, include_account
        tx = self.store.transactions.get(transaction_id)
        return tx if tx is not None and tx.user_id == user_id else None

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        limit: int = 50,
        offset: int = 0,
        **kwargs: Any,
    ) -> tuple[list[Transaction], int]:
        _ = kwargs
        rows = [t for t in self.store.transactions.values() if t.user_id == user_id]
        return rows[offset : offset + limit], len(rows)

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance


class _FakeMerchantRepo:
    def __init__(self, store: _CatStore) -> None:
        self.store = store

    async def add(self, merchant: Merchant) -> Merchant:
        _stamp(merchant)
        self.store.merchants[merchant.id] = merchant
        return merchant

    async def flush(self) -> None:
        return None

    async def get_by_id_for_user(
        self,
        merchant_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_aliases: bool = True,
    ) -> Merchant | None:
        _ = include_aliases
        m = self.store.merchants.get(merchant_id)
        if m is None or m.user_id != user_id:
            return None
        m.aliases = [a for a in self.store.aliases.values() if a.merchant_id == m.id]
        return m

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
        limit: int = 50,
        offset: int = 0,
        **kwargs: Any,
    ) -> tuple[list[Merchant], int]:
        _ = kwargs
        rows = [m for m in self.store.merchants.values() if m.user_id == user_id]
        return rows[offset : offset + limit], len(rows)


class _FakeAliasRepo:
    def __init__(self, store: _CatStore) -> None:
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


@pytest.mark.asyncio
async def test_categorization_endpoints_and_merchant_learning() -> None:
    user = User(id=uuid.uuid4(), email="cat-api@example.com", full_name="Cat API", is_active=True)
    store = _CatStore()
    now = datetime(2026, 3, 25, 15, 30, tzinfo=UTC)

    empty_sources: list[Any] = []
    tx_food = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=uuid.uuid4(),
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("420.00"),
            currency="INR",
            occurred_at=now,
            merchant_name="SWIGGY*BANGALORE",
            description="Food order",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.POSTED,
        )
    )
    tx_food.account = None
    tx_food.sources = empty_sources

    tx_custom_1 = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=uuid.uuid4(),
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("900.00"),
            currency="INR",
            occurred_at=now,
            merchant_name="BENGALURU CLUB",
            description="Club bill",
            payment_method=PaymentMethod.CREDIT_CARD,
            status=TransactionStatus.POSTED,
        )
    )
    tx_custom_1.account = None
    tx_custom_1.sources = empty_sources

    tx_custom_2 = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=uuid.uuid4(),
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("650.00"),
            currency="INR",
            occurred_at=now,
            merchant_name="BENGALURU CLUB",
            description="Another club visit",
            payment_method=PaymentMethod.CREDIT_CARD,
            status=TransactionStatus.POSTED,
        )
    )
    tx_custom_2.account = None
    tx_custom_2.sources = empty_sources

    for t in (tx_food, tx_custom_1, tx_custom_2):
        store.transactions[t.id] = t

    session: Any = _FakeSession()
    cat_svc = TransactionCategorizationService(session)
    fake_tx: Any = _FakeTxRepo(store)
    fake_merch: Any = _FakeMerchantRepo(store)
    fake_alias: Any = _FakeAliasRepo(store)
    cat_svc.tx_repo = fake_tx
    cat_svc.merchant_repo = fake_merch
    cat_svc.merchant_service.merchant_repo = fake_merch
    cat_svc.merchant_service.alias_repo = fake_alias

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_categorization_service] = lambda: cat_svc
    app.dependency_overrides[get_categorization_service_for_tx] = lambda: cat_svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # 1. List taxonomy
            tax_resp = await client.get("/api/v1/categories")
            assert tax_resp.status_code == 200
            names = {c["name"] for c in tax_resp.json()["categories"]}
            assert "Food and dining" in names
            assert "Rent and utilities" in names

            # 2. Classify preview
            classify_resp = await client.post(
                "/api/v1/categories/classify",
                json={"merchant_name": "APOLLO PHARMACY", "description": "Medicine"},
            )
            assert classify_resp.status_code == 200
            assert classify_resp.json()["category"] == "Healthcare"
            assert classify_resp.json()["provenance"] == "merchant_association"

            # 3. Categorize single transaction -> sets category, merchant_id, meal_context
            single_resp = await client.post(f"/api/v1/transactions/{tx_food.id}/categorize")
            assert single_resp.status_code == 200
            single_data = single_resp.json()
            assert single_data["transaction"]["category"] == "Food and dining"
            assert single_data["transaction"]["meal_context"] == "dinner"
            assert single_data["transaction"]["merchant_id"] is not None

            # 4. Categorize tx_custom_1 (initially Uncategorized), then override & learn merchant
            await client.post(f"/api/v1/transactions/{tx_custom_1.id}/categorize")
            override_resp = await client.post(
                f"/api/v1/transactions/{tx_custom_1.id}/category-override",
                json={
                    "category": "Entertainment",
                    "subcategory": "Social Club",
                    "learn_for_merchant": True,
                },
            )
            assert override_resp.status_code == 200
            assert override_resp.json()["categorization"]["provenance"] == "user_override"

            # 5. Batch categorize picks up tx_custom_2 and applies the learned merchant category!
            batch_resp = await client.post(
                "/api/v1/transactions/categorize-batch",
                json={"limit": 50, "overwrite": False},
            )
            assert batch_resp.status_code == 200
            batch_body = batch_resp.json()
            assert batch_body["skipped"] == 2  # tx_food and tx_custom_1 already categorized
            assert batch_body["updated"] == 1  # tx_custom_2 categorized
            assert tx_custom_2.category == "Entertainment"
            assert tx_custom_2.subcategory == "Social Club"
    finally:
        app.dependency_overrides.clear()
