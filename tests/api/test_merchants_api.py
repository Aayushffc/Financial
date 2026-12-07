"""API tests for Phase 4 Batch 2 merchant intelligence endpoints."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.merchants import get_merchant_service
from app.api.v1.endpoints.transactions import get_merchant_service_for_tx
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
from app.services.merchant_service import MerchantService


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


class _MerchantApiStore:
    def __init__(self) -> None:
        self.merchants: dict[uuid.UUID, Merchant] = {}
        self.aliases: dict[uuid.UUID, MerchantAlias] = {}
        self.transactions: dict[uuid.UUID, Transaction] = {}


class _FakeMerchantRepo:
    def __init__(self, store: _MerchantApiStore) -> None:
        self.store = store

    async def add(self, merchant: Merchant) -> Merchant:
        _stamp(merchant)
        self.store.merchants[merchant.id] = merchant
        return merchant

    async def delete(self, merchant: Merchant) -> None:
        self.store.merchants.pop(merchant.id, None)
        for alias_id in [a.id for a in self.store.aliases.values() if a.merchant_id == merchant.id]:
            self.store.aliases.pop(alias_id, None)

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

    async def get_by_id_for_user(
        self,
        merchant_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_aliases: bool = True,
    ) -> Merchant | None:
        m = self.store.merchants.get(merchant_id)
        if m is None or m.user_id != user_id:
            return None
        if include_aliases:
            m.aliases = [a for a in self.store.aliases.values() if a.merchant_id == m.id]
        return m

    async def get_by_normalized_key(
        self,
        user_id: uuid.UUID,
        normalized_key: str,
        *,
        include_aliases: bool = True,
    ) -> Merchant | None:
        for m in self.store.merchants.values():
            if m.user_id == user_id and m.normalized_key == normalized_key:
                if include_aliases:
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
        rows: list[Merchant] = []
        for m in self.store.merchants.values():
            if m.user_id != user_id:
                continue
            if search and search.lower() not in m.canonical_name.lower():
                continue
            if category and m.default_category != category:
                continue
            m.aliases = [a for a in self.store.aliases.values() if a.merchant_id == m.id]
            rows.append(m)
        return rows[offset : offset + limit], len(rows)

    async def reassign_transactions(
        self,
        user_id: uuid.UUID,
        *,
        from_merchant_id: uuid.UUID,
        to_merchant_id: uuid.UUID,
        to_canonical_name: str,
    ) -> None:
        for tx in self.store.transactions.values():
            if tx.user_id == user_id and tx.merchant_id == from_merchant_id:
                tx.merchant_id = to_merchant_id
                tx.merchant_name = to_canonical_name


class _FakeAliasRepo:
    def __init__(self, store: _MerchantApiStore) -> None:
        self.store = store

    async def add(self, alias: MerchantAlias) -> MerchantAlias:
        _stamp(alias)
        self.store.aliases[alias.id] = alias
        return alias

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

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


class _FakeTxRepo:
    def __init__(self, store: _MerchantApiStore) -> None:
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

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance


@pytest.mark.asyncio
async def test_merchant_intelligence_api_flow() -> None:
    user = User(
        id=uuid.uuid4(),
        email="merch-api@example.com",
        full_name="Merch API",
        is_active=True,
    )
    store = _MerchantApiStore()
    now = datetime(2026, 3, 25, 19, 0, tzinfo=UTC)

    tx = _stamp(
        Transaction(
            id=uuid.uuid4(),
            user_id=user.id,
            account_id=uuid.uuid4(),
            direction=TransactionDirection.DEBIT,
            kind=TransactionKind.EXPENSE,
            amount=Decimal("620.00"),
            currency="INR",
            occurred_at=now,
            merchant_name="RAZORPAY*SWIGGY INSTAMART",
            description="UPI/DR/412345678901/SWIGGY/HDFC",
            payment_method=PaymentMethod.UPI,
            status=TransactionStatus.POSTED,
        )
    )
    tx.account = None
    empty_sources: list[Any] = []
    tx.sources = empty_sources
    store.transactions[tx.id] = tx

    session: Any = _FakeSession()
    svc = MerchantService(session)
    fake_m_repo: Any = _FakeMerchantRepo(store)
    fake_a_repo: Any = _FakeAliasRepo(store)
    fake_t_repo: Any = _FakeTxRepo(store)
    svc.merchant_repo = fake_m_repo
    svc.alias_repo = fake_a_repo
    svc.tx_repo = fake_t_repo

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_merchant_service] = lambda: svc
    app.dependency_overrides[get_merchant_service_for_tx] = lambda: svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # 1. Create canonical merchant with alias
            create_resp = await client.post(
                "/api/v1/merchants",
                json={
                    "canonical_name": "Uber",
                    "default_category": "Transportation",
                    "default_subcategory": "Ride Hailing",
                    "aliases": ["UBER TRIP HELP"],
                },
            )
            assert create_resp.status_code == 201
            uber_id = create_resp.json()["id"]

            # Duplicate canonical key rejected with 409
            dup_resp = await client.post(
                "/api/v1/merchants",
                json={"canonical_name": "UBER"},
            )
            assert dup_resp.status_code == 409

            # 2. Add another alias & update confirmation/category
            alias_resp = await client.post(
                f"/api/v1/merchants/{uber_id}/aliases",
                json={"raw_pattern": "UBER*TRIP MUMBAI", "source_type": "card_statement_line"},
            )
            assert alias_resp.status_code == 201

            # 3. Resolve noisy alias against created merchant
            resolve_resp = await client.post(
                "/api/v1/merchants/resolve",
                json={"raw_merchant_name": "UBER*TRIP MUMBAI"},
            )
            assert resolve_resp.status_code == 200
            assert resolve_resp.json()["merchant_id"] == uber_id
            assert resolve_resp.json()["match_source"] == "user_alias"

            # 4. Resolve canonical merchant onto an unlinked Transaction
            tx_resolve_resp = await client.post(
                f"/api/v1/transactions/{tx.id}/resolve-merchant",
            )
            assert tx_resolve_resp.status_code == 200
            tx_body = tx_resolve_resp.json()
            assert tx_body["merchant_id"] is not None
            assert tx_body["merchant_name"] == "Swiggy"
            assert tx_body["category"] == "Food and dining"

            # 5. Merge a duplicate merchant into Swiggy
            dup_merch = await client.post(
                "/api/v1/merchants",
                json={
                    "canonical_name": "Swiggy Bundl",
                    "aliases": ["BUNDL TECHNOLOGIES"],
                },
            )
            assert dup_merch.status_code == 201
            swiggy_id = tx_body["merchant_id"]
            merge_resp = await client.post(
                f"/api/v1/merchants/{swiggy_id}/merge",
                json={"source_merchant_id": dup_merch.json()["id"]},
            )
            assert merge_resp.status_code == 200
            alias_patterns = {a["raw_pattern"] for a in merge_resp.json()["aliases"]}
            assert "BUNDL TECHNOLOGIES" in alias_patterns
            assert "Swiggy Bundl" in alias_patterns
    finally:
        app.dependency_overrides.clear()
