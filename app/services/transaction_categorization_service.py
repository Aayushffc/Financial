"""Transaction categorization service using deterministic rules, merchants, and optional LLM."""

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError, ExternalServiceError, NotFoundError
from app.infra.llm import GroqLLMClient
from app.models.merchant import Merchant
from app.models.transaction import (
    MealContext,
    Transaction,
    TransactionDirection,
    TransactionKind,
)
from app.models.user import User
from app.repositories.merchant_repository import MerchantRepository
from app.repositories.transaction_repository import TransactionRepository
from app.schemas.categorization import (
    CategoryDefinitionResponse,
    CategoryOverrideRequest,
    CategoryTaxonomyResponse,
    TransactionBatchCategorizeRequest,
    TransactionBatchCategorizeResponse,
    TransactionCategorizationResult,
    TransactionCategorizeApplyRequest,
    TransactionCategorizeApplyResponse,
    TransactionCategorizeRequest,
)
from app.schemas.merchant import MerchantResolveRequest
from app.services.merchant_service import MerchantService
from app.services.transaction_service import _serialize_transaction

_IST_TZ = timezone(timedelta(hours=5, minutes=30), name="IST")


@dataclass(frozen=True, slots=True)
class CategorySpec:
    """Canonical category specification."""

    name: str
    description: str
    subcategories: tuple[str, ...]


CANONICAL_CATEGORY_SPECS: tuple[CategorySpec, ...] = (
    CategorySpec(
        "Food and dining",
        "Restaurants, cafes, food delivery, and dining out",
        ("Food Delivery", "Restaurants & Cafes", "Fast Food", "Coffee", "Dining"),
    ),
    CategorySpec(
        "Groceries",
        "Supermarkets, kirana stores, fruits, vegetables, and quick-commerce groceries",
        ("Supermarket", "Online Grocery", "Quick Commerce", "Fresh Produce"),
    ),
    CategorySpec(
        "Shopping",
        "E-commerce, apparel, electronics, books, and personal care purchases",
        ("E-Commerce", "Fashion", "Electronics", "Personal Care", "Retail"),
    ),
    CategorySpec(
        "Transportation",
        "Ride hailing, metro, fuel, flights, rail travel, tolls, and parking",
        ("Ride Hailing", "Fuel", "Rail Travel", "Flights", "Travel Booking", "Transit"),
    ),
    CategorySpec(
        "Rent and utilities",
        "Rent, electricity, water, gas, broadband, mobile bills, and society maintenance",
        ("Rent", "Electricity", "Telecom & Internet", "Broadband", "Utilities"),
    ),
    CategorySpec(
        "Entertainment",
        "Streaming subscriptions, movies, music, gaming, and live events",
        ("Streaming", "Music Streaming", "Movies & Events", "Gaming"),
    ),
    CategorySpec(
        "Healthcare",
        "Pharmacies, doctor visits, diagnostics, hospitals, and medical expenses",
        ("Pharmacy", "Hospital & Clinic", "Diagnostics", "Medical"),
    ),
    CategorySpec(
        "Salary and income",
        "Salary deposits, freelance earnings, dividends, interest, and standalone refunds",
        ("Salary", "Dividend & Interest", "Freelance", "Refund & Cashback", "Income"),
    ),
    CategorySpec(
        "Transfers",
        "Internal account-to-account transfers and credit card bill settlements",
        ("Self Transfer", "Card Bill Settlement", "P2P Transfer"),
    ),
)

CANONICAL_CATEGORY_NAMES: frozenset[str] = frozenset(spec.name for spec in CANONICAL_CATEGORY_SPECS)


@dataclass(frozen=True, slots=True)
class _KeywordRule:
    """Deterministic keyword regex rule mapping text cues to category & subcategory."""

    rule_id: str
    category: str
    subcategory: str
    confidence: Decimal
    pattern: re.Pattern[str]


_KEYWORD_RULES: tuple[_KeywordRule, ...] = (
    _KeywordRule(
        "kw_rent",
        "Rent and utilities",
        "Rent",
        Decimal("0.880"),
        re.compile(r"\b(?:house\s+rent|monthly\s+rent|pg\s+rent|lease\s+rent|landlord)\b", re.I),
    ),
    _KeywordRule(
        "kw_utilities",
        "Rent and utilities",
        "Utilities",
        Decimal("0.860"),
        re.compile(
            r"\b(?:electricity|power\s+bill|water\s+bill|gas\s+bill|cylinder|broadband|"
            r"wifi|fiber|recharge|postpaid|prepaid|society\s+maintenance|dth)\b",
            re.I,
        ),
    ),
    _KeywordRule(
        "kw_healthcare",
        "Healthcare",
        "Pharmacy",
        Decimal("0.870"),
        re.compile(
            r"\b(?:pharmacy|chemist|medicine|medical|hospital|clinic|dental|doctor|"
            r"diagnostic|pathology|lab\s+test|apollo|1mg|pharmeasy|netmeds)\b",
            re.I,
        ),
    ),
    _KeywordRule(
        "kw_groceries",
        "Groceries",
        "Supermarket",
        Decimal("0.860"),
        re.compile(
            r"\b(?:grocery|groceries|supermarket|kirana|vegetables|fruits|milk|dairy|"
            r"bakery|provision|bigbasket|blinkit|zepto|instamart|dmart)\b",
            re.I,
        ),
    ),
    _KeywordRule(
        "kw_food_dining",
        "Food and dining",
        "Dining",
        Decimal("0.850"),
        re.compile(
            r"\b(?:restaurant|cafe|coffee|dinner|lunch|breakfast|brunch|snacks|biryani|"
            r"pizza|burger|chai|tea|zomato|swiggy|starbucks|mcdonalds|kfc|dominos)\b",
            re.I,
        ),
    ),
    _KeywordRule(
        "kw_transport",
        "Transportation",
        "Transit",
        Decimal("0.850"),
        re.compile(
            r"\b(?:uber|ola|rapido|cab|taxi|auto\s+rickshaw|metro|petrol|diesel|fuel|"
            r"fastag|toll|parking|flight|airline|airways|railway|train|irctc|indigo)\b",
            re.I,
        ),
    ),
    _KeywordRule(
        "kw_entertainment",
        "Entertainment",
        "Streaming",
        Decimal("0.850"),
        re.compile(
            r"\b(?:netflix|spotify|hotstar|prime\s+video|youtube\s+premium|movie|cinema|"
            r"pvr|inox|concert|bookmyshow|gaming|playstation|steam)\b",
            re.I,
        ),
    ),
    _KeywordRule(
        "kw_shopping",
        "Shopping",
        "Retail",
        Decimal("0.820"),
        re.compile(
            r"\b(?:amazon|flipkart|myntra|ajio|nykaa|meesho|mall|apparel|clothing|"
            r"shoes|electronics|laptop|mobile|furniture|bookstore|croma)\b",
            re.I,
        ),
    ),
    _KeywordRule(
        "kw_salary_income",
        "Salary and income",
        "Salary",
        Decimal("0.880"),
        re.compile(r"\b(?:salary|payroll|stipend|dividend|interest\s+credit)\b", re.I),
    ),
)


def infer_meal_context(occurred_at: datetime | None) -> MealContext | None:
    """Infer meal time-of-day context from timestamp in IST."""
    if occurred_at is None:
        return None
    local_dt = occurred_at.astimezone(_IST_TZ)
    hour = local_dt.hour
    if 5 <= hour < 11:
        return MealContext.BREAKFAST
    if 11 <= hour < 16:
        return MealContext.LUNCH
    if 16 <= hour < 19:
        return MealContext.SNACK
    if 19 <= hour < 23:
        return MealContext.DINNER
    return MealContext.LATE_NIGHT


def get_category_taxonomy(
    transaction_counts: dict[str | None, int] | None = None,
) -> CategoryTaxonomyResponse:
    """Return the canonical category taxonomy with optional user transaction counts."""
    counts = transaction_counts or {}
    return CategoryTaxonomyResponse(
        categories=[
            CategoryDefinitionResponse(
                name=spec.name,
                description=spec.description,
                subcategories=list(spec.subcategories),
                transaction_count=counts.get(spec.name, 0),
            )
            for spec in CANONICAL_CATEGORY_SPECS
        ],
        uncategorized_transaction_count=counts.get(None, 0),
    )


class TransactionCategorizationService:
    """Assigns canonical categories with confidence and provenance using rules + optional LLM."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        llm_client: GroqLLMClient | None = None,
    ) -> None:
        """Initialize the categorization service with repositories and optional LLM client."""
        self.session = session
        self.tx_repo = TransactionRepository(session)
        self.merchant_repo = MerchantRepository(session)
        self.merchant_service = MerchantService(session)
        self.llm_client = llm_client or GroqLLMClient()

    async def _llm_fallback_classify(
        self,
        payload: TransactionCategorizeRequest,
    ) -> tuple[str, str | None, Decimal] | None:
        """Ask Groq LLM to classify uncertain transactions strictly into canonical categories."""
        if not self.llm_client.is_configured:
            return None

        allowed = ", ".join(spec.name for spec in CANONICAL_CATEGORY_SPECS)
        system_prompt = (
            "You classify personal finance transactions into exactly one category from this "
            f"list: [{allowed}]. Use 'Transfers' ONLY for self-transfers or paying off a credit "
            "card bill — NEVER for ordinary credit card purchases. Respond strictly as JSON with "
            'keys: "category" (exact string from list), "subcategory" (short string or null), '
            '"confidence" (float 0.50 to 0.85).'
        )
        user_prompt = (
            f"Merchant: {payload.merchant_name or 'unknown'}\n"
            f"Description: {payload.description or 'none'}\n"
            f"Amount: {payload.amount or 'unknown'}\n"
            f"Direction: {payload.direction.value if payload.direction else 'unknown'}\n"
            f"Kind: {payload.kind.value if payload.kind else 'unknown'}\n"
            "Payment method: "
            f"{payload.payment_method.value if payload.payment_method else 'unknown'}"
        )
        try:
            raw = await self.llm_client.complete_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
        except ExternalServiceError:
            return None

        cat = raw.get("category")
        if not isinstance(cat, str) or cat.strip() not in CANONICAL_CATEGORY_NAMES:
            return None
        sub = raw.get("subcategory")
        sub_str = sub.strip()[:64] if isinstance(sub, str) and sub.strip() else None

        raw_conf = raw.get("confidence", 0.72)
        try:
            conf_dec = Decimal(str(raw_conf)).quantize(Decimal("0.001"))
        except Exception:
            conf_dec = Decimal("0.720")
        conf_dec = min(max(conf_dec, Decimal("0.500")), Decimal("0.850"))
        return cat.strip(), sub_str, conf_dec

    async def categorize_preview(
        self,
        user: User,
        payload: TransactionCategorizeRequest,
        *,
        existing_merchant: Merchant | None = None,
    ) -> TransactionCategorizationResult:
        """Determine category, subcategory, confidence, and provenance for a transaction input."""
        combined_text = " ".join(
            part for part in (payload.merchant_name or "", payload.description or "") if part
        )

        # 1. Structural transaction-kind rules (Transfers, Card bill settlements, Salary/Income)
        if payload.kind == TransactionKind.TRANSFER:
            return TransactionCategorizationResult(
                category="Transfers",
                subcategory="Self Transfer",
                confidence=Decimal("0.980"),
                provenance="transaction_kind_rule",
                matched_rule="kind:transfer",
            )
        if payload.kind == TransactionKind.CARD_PAYMENT:
            return TransactionCategorizationResult(
                category="Transfers",
                subcategory="Card Bill Settlement",
                confidence=Decimal("0.980"),
                provenance="transaction_kind_rule",
                matched_rule="kind:card_payment",
            )
        if payload.kind == TransactionKind.INCOME:
            lowered = combined_text.lower()
            sub = "Salary" if "salary" in lowered or "payroll" in lowered else (
                "Dividend & Interest"
                if "dividend" in lowered or "interest" in lowered
                else "Income"
            )
            return TransactionCategorizationResult(
                category="Salary and income",
                subcategory=sub,
                confidence=Decimal("0.960"),
                provenance="transaction_kind_rule",
                matched_rule=f"kind:income:{sub.lower()}",
            )

        # 2. Merchant association (explicit linked Merchant or non-mutating Merchant resolution)
        resolved_merchant_id: uuid.UUID | None = None
        resolved_merchant_name: str | None = None
        if existing_merchant is not None:
            resolved_merchant_id = existing_merchant.id
            resolved_merchant_name = existing_merchant.canonical_name
            if existing_merchant.default_category:
                prov = (
                    "user_confirmed_merchant"
                    if existing_merchant.is_user_confirmed
                    else "merchant_association"
                )
                conf = (
                    Decimal("0.970")
                    if existing_merchant.is_user_confirmed
                    else existing_merchant.category_confidence
                )
                meal = (
                    infer_meal_context(payload.occurred_at)
                    if existing_merchant.default_category == "Food and dining"
                    else None
                )
                return TransactionCategorizationResult(
                    category=existing_merchant.default_category,
                    subcategory=(
                        "Refund"
                        if payload.kind == TransactionKind.REFUND
                        else existing_merchant.default_subcategory
                    ),
                    meal_context=meal,
                    confidence=conf,
                    provenance=prov,
                    matched_rule=f"merchant:{existing_merchant.normalized_key}",
                    merchant_id=existing_merchant.id,
                    canonical_merchant_name=existing_merchant.canonical_name,
                )

        if payload.merchant_name or payload.description:
            merch_res = await self.merchant_service.resolve_merchant(
                user,
                MerchantResolveRequest(
                    raw_merchant_name=payload.merchant_name,
                    description=(payload.description or "")[:2000] or None,
                    auto_create=False,
                    increment_usage=False,
                ),
            )
            resolved_merchant_id = merch_res.merchant_id
            resolved_merchant_name = merch_res.canonical_name
            if merch_res.suggested_category:
                is_user_confirmed = (
                    merch_res.merchant is not None and merch_res.merchant.is_user_confirmed
                )
                prov = "user_confirmed_merchant" if is_user_confirmed else "merchant_association"
                conf = (
                    Decimal("0.970")
                    if is_user_confirmed
                    else min(merch_res.confidence, Decimal("0.930"))
                )
                meal = (
                    infer_meal_context(payload.occurred_at)
                    if merch_res.suggested_category == "Food and dining"
                    else None
                )
                return TransactionCategorizationResult(
                    category=merch_res.suggested_category,
                    subcategory=(
                        "Refund"
                        if payload.kind == TransactionKind.REFUND
                        else merch_res.suggested_subcategory
                    ),
                    meal_context=meal,
                    confidence=conf,
                    provenance=prov,
                    matched_rule=f"merchant_resolve:{merch_res.match_source}",
                    merchant_id=merch_res.merchant_id,
                    canonical_merchant_name=merch_res.canonical_name,
                )

        # 3. Deterministic keyword rules
        for rule in _KEYWORD_RULES:
            if rule.pattern.search(combined_text):
                meal = (
                    infer_meal_context(payload.occurred_at)
                    if rule.category == "Food and dining"
                    else None
                )
                return TransactionCategorizationResult(
                    category=rule.category,
                    subcategory=(
                        "Refund" if payload.kind == TransactionKind.REFUND else rule.subcategory
                    ),
                    meal_context=meal,
                    confidence=rule.confidence,
                    provenance="keyword_rule",
                    matched_rule=rule.rule_id,
                    merchant_id=resolved_merchant_id,
                    canonical_merchant_name=resolved_merchant_name,
                )

        if (
            payload.kind == TransactionKind.REFUND
            or payload.direction == TransactionDirection.CREDIT
        ):
            if payload.kind == TransactionKind.REFUND:
                return TransactionCategorizationResult(
                    category="Salary and income",
                    subcategory="Refund & Cashback",
                    confidence=Decimal("0.820"),
                    provenance="transaction_kind_rule",
                    matched_rule="kind:refund",
                    merchant_id=resolved_merchant_id,
                    canonical_merchant_name=resolved_merchant_name,
                )

        # 4. Optional LLM classification for ambiguous transactions
        if payload.use_llm_fallback:
            llm_out = await self._llm_fallback_classify(payload)
            if llm_out is not None:
                llm_cat, llm_sub, llm_conf = llm_out
                meal = (
                    infer_meal_context(payload.occurred_at)
                    if llm_cat == "Food and dining"
                    else None
                )
                return TransactionCategorizationResult(
                    category=llm_cat,
                    subcategory=llm_sub,
                    meal_context=meal,
                    confidence=llm_conf,
                    provenance="llm_fallback",
                    matched_rule="groq_llm",
                    merchant_id=resolved_merchant_id,
                    canonical_merchant_name=resolved_merchant_name,
                    llm_used=True,
                )

        # 5. Safe uncategorized fallback
        return TransactionCategorizationResult(
            category="Uncategorized",
            subcategory=None,
            meal_context=None,
            confidence=Decimal("0.000"),
            provenance="uncategorized",
            matched_rule=None,
            merchant_id=resolved_merchant_id,
            canonical_merchant_name=resolved_merchant_name,
        )

    async def categorize_transaction(
        self,
        user: User,
        transaction_id: uuid.UUID,
        options: TransactionCategorizeApplyRequest | None = None,
    ) -> TransactionCategorizeApplyResponse:
        """Categorize a stored ``Transaction`` and persist category, merchant, and meal context."""
        opts = options or TransactionCategorizeApplyRequest()
        tx: Transaction | None = await self.tx_repo.get_by_id_for_user(
            transaction_id,
            user.id,
            include_sources=True,
            include_account=True,
        )
        if tx is None:
            raise NotFoundError("Transaction not found")

        if tx.category and not opts.overwrite:
            existing_res = TransactionCategorizationResult(
                category=tx.category,
                subcategory=tx.subcategory,
                meal_context=tx.meal_context,
                confidence=Decimal("1.000"),
                provenance="existing_category",
                matched_rule="preserved",
                merchant_id=tx.merchant_id,
                canonical_merchant_name=tx.merchant_name,
            )
            return TransactionCategorizeApplyResponse(
                transaction=_serialize_transaction(tx),
                categorization=existing_res,
            )

        existing_merchant: Merchant | None = None
        if tx.merchant_id is not None:
            existing_merchant = await self.merchant_repo.get_by_id_for_user(
                tx.merchant_id,
                user.id,
                include_aliases=True,
            )
        elif opts.resolve_merchant_first and (tx.merchant_name or tx.description):
            resolved = await self.merchant_service.resolve_merchant(
                user,
                MerchantResolveRequest(
                    raw_merchant_name=tx.merchant_name,
                    description=(tx.description or "")[:2000] or None,
                    source_type="categorization",
                    auto_create=True,
                    increment_usage=False,
                ),
            )
            if resolved.merchant_id is not None:
                tx.merchant_id = resolved.merchant_id
                existing_merchant = await self.merchant_repo.get_by_id_for_user(
                    resolved.merchant_id,
                    user.id,
                    include_aliases=True,
                )
            if resolved.canonical_name:
                tx.merchant_name = resolved.canonical_name

        req = TransactionCategorizeRequest(
            merchant_name=tx.merchant_name,
            description=tx.description,
            amount=tx.amount,
            direction=tx.direction,
            kind=tx.kind,
            payment_method=tx.payment_method,
            occurred_at=tx.occurred_at,
            use_llm_fallback=opts.use_llm_fallback,
        )
        cat_res = await self.categorize_preview(user, req, existing_merchant=existing_merchant)

        if cat_res.category != "Uncategorized":
            tx.category = cat_res.category
            tx.subcategory = cat_res.subcategory
            if cat_res.meal_context is not None and tx.meal_context is None:
                tx.meal_context = cat_res.meal_context

        await self.tx_repo.flush()
        await self.tx_repo.refresh(tx, attribute_names=["updated_at"])
        return TransactionCategorizeApplyResponse(
            transaction=_serialize_transaction(tx),
            categorization=cat_res,
        )

    async def categorize_batch(
        self,
        user: User,
        payload: TransactionBatchCategorizeRequest,
    ) -> TransactionBatchCategorizeResponse:
        """Categorize uncategorized (or all when ``overwrite=True``) transactions for ``user``."""
        rows, _ = await self.tx_repo.list_by_user(user.id, limit=payload.limit, offset=0)
        items: list[TransactionCategorizeApplyResponse] = []
        updated = 0
        skipped = 0
        uncategorized = 0

        for tx in rows:
            if tx.category and not payload.overwrite:
                skipped += 1
                continue
            applied = await self.categorize_transaction(
                user,
                tx.id,
                TransactionCategorizeApplyRequest(
                    overwrite=payload.overwrite,
                    use_llm_fallback=payload.use_llm_fallback,
                    resolve_merchant_first=True,
                ),
            )
            items.append(applied)
            if applied.categorization.category == "Uncategorized":
                uncategorized += 1
            else:
                updated += 1

        return TransactionBatchCategorizeResponse(
            scanned=len(rows),
            updated=updated,
            skipped=skipped,
            uncategorized=uncategorized,
            items=items,
        )

    async def override_category(
        self,
        user: User,
        transaction_id: uuid.UUID,
        payload: CategoryOverrideRequest,
    ) -> TransactionCategorizeApplyResponse:
        """Manually assign a transaction category and optionally learn it for the merchant."""
        category = payload.category.strip()
        if category not in CANONICAL_CATEGORY_NAMES:
            raise DomainValidationError(
                f"Unknown category '{category}'. Allowed: {sorted(CANONICAL_CATEGORY_NAMES)}"
            )

        tx: Transaction | None = await self.tx_repo.get_by_id_for_user(
            transaction_id,
            user.id,
            include_sources=True,
            include_account=True,
        )
        if tx is None:
            raise NotFoundError("Transaction not found")

        tx.category = category
        tx.subcategory = payload.subcategory.strip() if payload.subcategory else None

        if payload.learn_for_merchant and tx.merchant_id is not None:
            merchant = await self.merchant_repo.get_by_id_for_user(
                tx.merchant_id,
                user.id,
                include_aliases=False,
            )
            if merchant is not None:
                merchant.default_category = category
                merchant.default_subcategory = tx.subcategory
                merchant.category_confidence = Decimal("1.000")
                merchant.is_user_confirmed = True
                await self.merchant_repo.flush()

        await self.tx_repo.flush()
        await self.tx_repo.refresh(tx, attribute_names=["updated_at"])

        return TransactionCategorizeApplyResponse(
            transaction=_serialize_transaction(tx),
            categorization=TransactionCategorizationResult(
                category=category,
                subcategory=tx.subcategory,
                meal_context=tx.meal_context,
                confidence=Decimal("1.000"),
                provenance="user_override",
                matched_rule="manual_override",
                merchant_id=tx.merchant_id,
                canonical_merchant_name=tx.merchant_name,
            ),
        )
