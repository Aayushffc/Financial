"""Unit tests for Phase 4 Batch 3 deterministic and LLM-fallback categorization."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.core.exceptions import ExternalServiceError
from app.models.merchant import Merchant, MerchantAlias
from app.models.transaction import (
    MealContext,
    TransactionDirection,
    TransactionKind,
)
from app.models.user import User
from app.schemas.categorization import TransactionCategorizeRequest
from app.services.transaction_categorization_service import (
    CANONICAL_CATEGORY_NAMES,
    TransactionCategorizationService,
    get_category_taxonomy,
    infer_meal_context,
)


class _DummySession:
    async def flush(self) -> None:
        return None


class _EmptyMerchantRepo:
    async def get_by_normalized_key(
        self,
        user_id: uuid.UUID,
        normalized_key: str,
        *,
        include_aliases: bool = True,
    ) -> Merchant | None:
        _ = user_id, normalized_key, include_aliases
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
        _ = user_id, search, category, limit, offset
        return [], 0


class _EmptyAliasRepo:
    async def get_by_normalized_alias(
        self,
        user_id: uuid.UUID,
        normalized_alias: str,
    ) -> MerchantAlias | None:
        _ = user_id, normalized_alias
        return None


class _FakeLLMClient:
    def __init__(self, response: dict[str, Any] | Exception) -> None:
        self.response = response
        self.called = False

    @property
    def is_configured(self) -> bool:
        return True

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        _ = system_prompt, user_prompt, temperature
        self.called = True
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _build_service(*, llm_response: dict[str, Any] | Exception | None = None) -> (
    TransactionCategorizationService
):
    fake_llm: Any = _FakeLLMClient(llm_response) if llm_response is not None else None
    svc = TransactionCategorizationService(_DummySession(), llm_client=fake_llm)  # type: ignore[arg-type]
    fake_m_repo: Any = _EmptyMerchantRepo()
    fake_a_repo: Any = _EmptyAliasRepo()
    svc.merchant_service.merchant_repo = fake_m_repo
    svc.merchant_service.alias_repo = fake_a_repo
    return svc


class TestTaxonomyAndMealContext:
    """Validate canonical category list and IST meal-context inference."""

    def test_taxonomy_contains_all_required_categories(self) -> None:
        taxonomy = get_category_taxonomy()
        names = {c.name for c in taxonomy.categories}
        assert {
            "Food and dining",
            "Groceries",
            "Shopping",
            "Transportation",
            "Rent and utilities",
            "Entertainment",
            "Healthcare",
            "Salary and income",
            "Transfers",
        } <= names
        assert names == CANONICAL_CATEGORY_NAMES

    def test_infer_meal_context_ist(self) -> None:
        # 15:00 UTC == 20:30 IST -> dinner
        assert infer_meal_context(datetime(2026, 3, 15, 15, 0, tzinfo=UTC)) == MealContext.DINNER
        # 07:30 UTC == 13:00 IST -> lunch
        assert infer_meal_context(datetime(2026, 3, 15, 7, 30, tzinfo=UTC)) == MealContext.LUNCH


@pytest.mark.asyncio
async def test_deterministic_categorization_rules_and_merchant_precedence() -> None:
    user = User(id=uuid.uuid4(), email="cat@example.com", full_name="Cat User", is_active=True)
    svc = _build_service()

    # 1. Structural transfer / income kinds
    transfer_res = await svc.categorize_preview(
        user,
        TransactionCategorizeRequest(
            description="Self transfer to ICICI",
            kind=TransactionKind.TRANSFER,
        ),
    )
    assert transfer_res.category == "Transfers"
    assert transfer_res.provenance == "transaction_kind_rule"

    salary_res = await svc.categorize_preview(
        user,
        TransactionCategorizeRequest(
            description="NEFT Payroll Deposit",
            kind=TransactionKind.INCOME,
            direction=TransactionDirection.CREDIT,
        ),
    )
    assert salary_res.category == "Salary and income"
    assert salary_res.subcategory == "Salary"

    # 2. Catalog merchant + meal context
    swiggy_res = await svc.categorize_preview(
        user,
        TransactionCategorizeRequest(
            merchant_name="SWIGGY*BANGALORE",
            occurred_at=datetime(2026, 3, 15, 15, 0, tzinfo=UTC),
        ),
    )
    assert swiggy_res.category == "Food and dining"
    assert swiggy_res.meal_context == MealContext.DINNER
    assert swiggy_res.provenance == "merchant_association"

    # 3. Deterministic keyword rules across core categories
    rent_res = await svc.categorize_preview(
        user,
        TransactionCategorizeRequest(description="Monthly house rent March 2026"),
    )
    assert rent_res.category == "Rent and utilities"
    assert rent_res.provenance == "keyword_rule"

    health_res = await svc.categorize_preview(
        user,
        TransactionCategorizeRequest(description="Dental clinic consultation fee"),
    )
    assert health_res.category == "Healthcare"

    # 4. User-confirmed merchant association beats everything else for expenses
    confirmed_merchant = Merchant(
        id=uuid.uuid4(),
        user_id=user.id,
        canonical_name="Local Organic Mart",
        normalized_key="localorganicmart",
        default_category="Groceries",
        default_subcategory="Organic",
        category_confidence=Decimal("1.000"),
        is_user_confirmed=True,
    )
    confirmed_res = await svc.categorize_preview(
        user,
        TransactionCategorizeRequest(merchant_name="Local Organic Mart"),
        existing_merchant=confirmed_merchant,
    )
    assert confirmed_res.category == "Groceries"
    assert confirmed_res.provenance == "user_confirmed_merchant"
    assert confirmed_res.confidence == Decimal("0.970")


@pytest.mark.asyncio
async def test_llm_fallback_only_runs_when_uncertain_and_validates_output() -> None:
    user = User(id=uuid.uuid4(), email="llm@example.com", full_name="LLM User", is_active=True)

    # Known keyword doesn't invoke LLM at all
    svc_with_llm = _build_service(
        llm_response={"category": "Shopping", "subcategory": "Books", "confidence": 0.80}
    )
    known = await svc_with_llm.categorize_preview(
        user,
        TransactionCategorizeRequest(
            description="Petrol refill at pump",
            use_llm_fallback=True,
        ),
    )
    assert known.category == "Transportation"
    assert known.llm_used is False
    assert svc_with_llm.llm_client.called is False  # type: ignore[attr-defined]

    # Ambiguous transaction triggers LLM fallback
    ambiguous = await svc_with_llm.categorize_preview(
        user,
        TransactionCategorizeRequest(
            merchant_name="Kiran Enterprises",
            description="POS purchase 4500",
            use_llm_fallback=True,
        ),
    )
    assert ambiguous.category == "Shopping"
    assert ambiguous.provenance == "llm_fallback"
    assert ambiguous.llm_used is True
    assert ambiguous.confidence == Decimal("0.800")

    # Hallucinated category or external error safely drops to Uncategorized
    svc_bad = _build_service(
        llm_response={"category": "Spaceships", "confidence": 0.99}
    )
    invalid = await svc_bad.categorize_preview(
        user,
        TransactionCategorizeRequest(merchant_name="Mystery Vendor", use_llm_fallback=True),
    )
    assert invalid.category == "Uncategorized"

    svc_err = _build_service(llm_response=ExternalServiceError("Groq timeout"))
    failed = await svc_err.categorize_preview(
        user,
        TransactionCategorizeRequest(merchant_name="Mystery Vendor", use_llm_fallback=True),
    )
    assert failed.category == "Uncategorized"
