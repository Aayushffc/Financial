"""Application service for Merchant identification, alias learning, and category mapping."""

import re
import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.models.merchant import Merchant, MerchantAlias
from app.models.user import User
from app.repositories.merchant_repository import MerchantAliasRepository, MerchantRepository
from app.repositories.transaction_repository import TransactionRepository
from app.schemas.merchant import (
    MerchantAliasCreate,
    MerchantAliasResponse,
    MerchantCreate,
    MerchantListResponse,
    MerchantResolutionResponse,
    MerchantResolveRequest,
    MerchantResponse,
    MerchantUpdate,
)
from app.schemas.transaction import TransactionResponse
from app.services.transaction_match_service import compute_merchant_similarity
from app.services.transaction_normalization_service import clean_merchant_name
from app.services.transaction_service import _serialize_transaction

_KEY_STRIP_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True, slots=True)
class CatalogMerchantEntry:
    """Built-in canonical merchant identity with aliases and default category."""

    canonical_name: str
    normalized_key: str
    default_category: str
    default_subcategory: str | None
    aliases: tuple[str, ...]


_BUILTIN_MERCHANT_CATALOG: tuple[CatalogMerchantEntry, ...] = (
    # Food & dining
    CatalogMerchantEntry(
        "Swiggy", "swiggy", "Food and dining", "Food Delivery", ("swiggy", "bundl")
    ),
    CatalogMerchantEntry(
        "Zomato", "zomato", "Food and dining", "Food Delivery", ("zomato", "zmt")
    ),
    CatalogMerchantEntry(
        "Starbucks", "starbucks", "Food and dining", "Coffee", ("starbucks", "tatastarbucks")
    ),
    CatalogMerchantEntry(
        "Domino's", "dominos", "Food and dining", "Fast Food", ("dominos", "jubilantfood")
    ),
    CatalogMerchantEntry(
        "McDonald's", "mcdonalds", "Food and dining", "Fast Food", ("mcdonalds", "hardcastle")
    ),
    # Groceries
    CatalogMerchantEntry(
        "BigBasket", "bigbasket", "Groceries", "Online Grocery", ("bigbasket", "bbdaily")
    ),
    CatalogMerchantEntry(
        "Blinkit", "blinkit", "Groceries", "Quick Commerce", ("blinkit", "grofers")
    ),
    CatalogMerchantEntry(
        "Zepto", "zepto", "Groceries", "Quick Commerce", ("zepto", "zeptonow", "kiranakart")
    ),
    CatalogMerchantEntry(
        "DMart", "dmart", "Groceries", "Supermarket", ("dmart", "avenuesupermarts")
    ),
    # Shopping
    CatalogMerchantEntry(
        "Amazon",
        "amazon",
        "Shopping",
        "E-Commerce",
        ("amazon", "amzn", "amznmktp", "amazonpay", "amazonindia"),
    ),
    CatalogMerchantEntry(
        "Flipkart", "flipkart", "Shopping", "E-Commerce", ("flipkart", "ekart", "fkrt")
    ),
    CatalogMerchantEntry("Myntra", "myntra", "Shopping", "Fashion", ("myntra",)),
    CatalogMerchantEntry("Nykaa", "nykaa", "Shopping", "Personal Care", ("nykaa",)),
    CatalogMerchantEntry("Apple", "apple", "Shopping", "Electronics", ("apple", "applestore")),
    # Transportation
    CatalogMerchantEntry("Uber", "uber", "Transportation", "Ride Hailing", ("uber", "uberindia")),
    CatalogMerchantEntry(
        "Ola", "ola", "Transportation", "Ride Hailing", ("ola", "olacabs", "anitech")
    ),
    CatalogMerchantEntry("Rapido", "rapido", "Transportation", "Ride Hailing", ("rapido",)),
    CatalogMerchantEntry("IRCTC", "irctc", "Transportation", "Rail Travel", ("irctc",)),
    CatalogMerchantEntry(
        "IndiGo", "indigo", "Transportation", "Flights", ("indigo", "interglobe")
    ),
    CatalogMerchantEntry(
        "MakeMyTrip", "makemytrip", "Transportation", "Travel Booking", ("makemytrip", "mmt")
    ),
    # Rent and utilities
    CatalogMerchantEntry(
        "Airtel", "airtel", "Rent and utilities", "Telecom & Internet", ("airtel", "bhartiairtel")
    ),
    CatalogMerchantEntry(
        "Jio", "jio", "Rent and utilities", "Telecom & Internet", ("jio", "reliancejio")
    ),
    CatalogMerchantEntry(
        "ACT Fibernet",
        "actfibernet",
        "Rent and utilities",
        "Broadband",
        ("actfibernet", "atriaconvergence"),
    ),
    CatalogMerchantEntry("BESCOM", "bescom", "Rent and utilities", "Electricity", ("bescom",)),
    CatalogMerchantEntry(
        "NoBroker", "nobroker", "Rent and utilities", "Rent", ("nobroker", "nobrokerpay")
    ),
    # Entertainment
    CatalogMerchantEntry("Netflix", "netflix", "Entertainment", "Streaming", ("netflix",)),
    CatalogMerchantEntry("Spotify", "spotify", "Entertainment", "Music Streaming", ("spotify",)),
    CatalogMerchantEntry(
        "BookMyShow", "bookmyshow", "Entertainment", "Movies & Events", ("bookmyshow", "bigtree")
    ),
    CatalogMerchantEntry(
        "Hotstar", "hotstar", "Entertainment", "Streaming", ("hotstar", "jiohotstar")
    ),
    # Healthcare
    CatalogMerchantEntry(
        "Apollo Pharmacy",
        "apollopharmacy",
        "Healthcare",
        "Pharmacy",
        ("apollo", "apollopharmacy"),
    ),
    CatalogMerchantEntry("PharmEasy", "pharmeasy", "Healthcare", "Pharmacy", ("pharmeasy",)),
    CatalogMerchantEntry("Tata 1mg", "tata1mg", "Healthcare", "Pharmacy", ("1mg", "tata1mg")),
    CatalogMerchantEntry("Practo", "practo", "Healthcare", "Consultation", ("practo",)),
)

_CATALOG_BY_ALIAS: dict[str, CatalogMerchantEntry] = {
    alias: entry
    for entry in _BUILTIN_MERCHANT_CATALOG
    for alias in entry.aliases
}


def normalize_merchant_key(name: str | None) -> str:
    """Reduce any merchant string into a lowercase alphanumeric lookup key."""
    if not name:
        return ""
    return _KEY_STRIP_RE.sub("", name.lower())


def _match_builtin_catalog(
    cleaned_name: str | None,
    raw_name: str | None,
) -> tuple[CatalogMerchantEntry, Decimal, str] | None:
    """Match cleaned or raw merchant text against the built-in merchant catalog."""
    candidates = [
        key
        for key in (normalize_merchant_key(cleaned_name), normalize_merchant_key(raw_name))
        if key
    ]
    for cand in candidates:
        if cand in _CATALOG_BY_ALIAS:
            return _CATALOG_BY_ALIAS[cand], Decimal("0.920"), "catalog_exact"

    for cand in candidates:
        for alias, entry in _CATALOG_BY_ALIAS.items():
            if len(alias) >= 4 and (cand.startswith(alias) or alias in cand):
                return entry, Decimal("0.890"), "catalog_exact"

    probe = cleaned_name or raw_name
    if probe:
        best_entry: CatalogMerchantEntry | None = None
        best_sim = 0.0
        for entry in _BUILTIN_MERCHANT_CATALOG:
            sim = compute_merchant_similarity(probe, entry.canonical_name)
            if sim is not None and sim > best_sim:
                best_sim = sim
                best_entry = entry
        if best_entry is not None and best_sim >= 0.85:
            score = Decimal(str(round(best_sim * 0.88, 3)))
            return best_entry, score, "catalog_fuzzy"
    return None


def _serialize_alias(alias: MerchantAlias) -> MerchantAliasResponse:
    """Serialize a ``MerchantAlias`` ORM instance."""
    return MerchantAliasResponse(
        id=alias.id,
        merchant_id=alias.merchant_id,
        raw_pattern=alias.raw_pattern,
        normalized_alias=alias.normalized_alias,
        source_type=alias.source_type,
        confidence=alias.confidence,
        match_count=alias.match_count,
        created_at=alias.created_at,
        updated_at=alias.updated_at,
    )


def _serialize_merchant(
    merchant: Merchant,
    *,
    aliases: list[MerchantAlias] | None = None,
) -> MerchantResponse:
    """Serialize a ``Merchant`` ORM entity without touching unloaded relationships."""
    resolved_aliases = aliases if aliases is not None else merchant.aliases
    return MerchantResponse(
        id=merchant.id,
        canonical_name=merchant.canonical_name,
        normalized_key=merchant.normalized_key,
        default_category=merchant.default_category,
        default_subcategory=merchant.default_subcategory,
        category_confidence=merchant.category_confidence,
        is_user_confirmed=merchant.is_user_confirmed,
        transaction_count=merchant.transaction_count,
        created_at=merchant.created_at,
        updated_at=merchant.updated_at,
        aliases=[_serialize_alias(alias) for alias in resolved_aliases],
    )


class MerchantService:
    """Coordinates merchant normalization, alias learning, category mapping, and merging."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the merchant service with session-bound repositories."""
        self.session = session
        self.merchant_repo = MerchantRepository(session)
        self.alias_repo = MerchantAliasRepository(session)
        self.tx_repo = TransactionRepository(session)

    async def create_merchant(
        self,
        user: User,
        payload: MerchantCreate,
    ) -> MerchantResponse:
        """Create a canonical Merchant and optional initial aliases for ``user``."""
        canonical = payload.canonical_name.strip()
        norm_key = normalize_merchant_key(canonical)
        if not norm_key:
            raise DomainValidationError("canonical_name must contain alphanumeric characters")

        existing = await self.merchant_repo.get_by_normalized_key(
            user.id,
            norm_key,
            include_aliases=True,
        )
        if existing is not None:
            raise ConflictError("A merchant with this normalized identity already exists")

        merchant = Merchant(
            user_id=user.id,
            canonical_name=canonical,
            normalized_key=norm_key,
            default_category=(
                payload.default_category.strip() if payload.default_category else None
            ),
            default_subcategory=(
                payload.default_subcategory.strip() if payload.default_subcategory else None
            ),
            category_confidence=payload.category_confidence,
            is_user_confirmed=payload.is_user_confirmed,
            transaction_count=0,
        )
        created_aliases: list[MerchantAlias] = []
        merchant.aliases = created_aliases
        await self.merchant_repo.add(merchant)

        seen_alias_keys: set[str] = set()
        for raw_alias in payload.aliases:
            alias_key = normalize_merchant_key(raw_alias)
            if not alias_key or alias_key in seen_alias_keys:
                continue
            existing_alias = await self.alias_repo.get_by_normalized_alias(user.id, alias_key)
            if existing_alias is not None:
                raise ConflictError(f"Alias '{raw_alias}' is already mapped to another merchant")
            seen_alias_keys.add(alias_key)
            alias = MerchantAlias(
                user_id=user.id,
                merchant_id=merchant.id,
                raw_pattern=raw_alias.strip()[:255],
                normalized_alias=alias_key[:255],
                source_type="manual",
                confidence=Decimal("0.980"),
                match_count=1,
            )
            await self.alias_repo.add(alias)
            created_aliases.append(alias)

        return _serialize_merchant(merchant, aliases=created_aliases)

    async def list_merchants(
        self,
        user: User,
        *,
        search: str | None = None,
        category: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> MerchantListResponse:
        """List canonical Merchants owned by ``user``."""
        rows, total = await self.merchant_repo.list_by_user(
            user.id,
            search=search,
            category=category,
            limit=limit,
            offset=offset,
        )
        items = [_serialize_merchant(row) for row in rows]
        return MerchantListResponse(items=items, total=total, limit=limit, offset=offset)

    async def get_merchant(
        self,
        user: User,
        merchant_id: uuid.UUID,
    ) -> MerchantResponse:
        """Fetch one canonical Merchant and its aliases."""
        merchant = await self.merchant_repo.get_by_id_for_user(
            merchant_id,
            user.id,
            include_aliases=True,
        )
        if merchant is None:
            raise NotFoundError("Merchant not found")
        return _serialize_merchant(merchant)

    async def update_merchant(
        self,
        user: User,
        merchant_id: uuid.UUID,
        payload: MerchantUpdate,
    ) -> MerchantResponse:
        """Update canonical name, category association, or confirmation status."""
        merchant = await self.merchant_repo.get_by_id_for_user(
            merchant_id,
            user.id,
            include_aliases=True,
        )
        if merchant is None:
            raise NotFoundError("Merchant not found")

        updates = payload.model_dump(exclude_unset=True)
        if "canonical_name" in updates and updates["canonical_name"] is not None:
            new_name = str(updates["canonical_name"]).strip()
            new_key = normalize_merchant_key(new_name)
            if not new_key:
                raise DomainValidationError("canonical_name must contain alphanumeric characters")
            if new_key != merchant.normalized_key:
                conflict = await self.merchant_repo.get_by_normalized_key(
                    user.id,
                    new_key,
                    include_aliases=False,
                )
                if conflict is not None and conflict.id != merchant.id:
                    raise ConflictError("Another merchant already uses that normalized key")
            merchant.canonical_name = new_name
            merchant.normalized_key = new_key

        for optional_str in ("default_category", "default_subcategory"):
            if optional_str in updates:
                val = updates[optional_str]
                cleaned = val.strip() if isinstance(val, str) and val.strip() else None
                setattr(merchant, optional_str, cleaned)

        if "category_confidence" in updates and updates["category_confidence"] is not None:
            merchant.category_confidence = updates["category_confidence"]
        if "is_user_confirmed" in updates and updates["is_user_confirmed"] is not None:
            merchant.is_user_confirmed = updates["is_user_confirmed"]

        await self.merchant_repo.flush()
        await self.merchant_repo.refresh(merchant, attribute_names=["updated_at"])
        return _serialize_merchant(merchant)

    async def add_alias(
        self,
        user: User,
        merchant_id: uuid.UUID,
        payload: MerchantAliasCreate,
    ) -> MerchantAliasResponse:
        """Bind an additional raw alias pattern to an existing canonical Merchant."""
        merchant = await self.merchant_repo.get_by_id_for_user(
            merchant_id,
            user.id,
            include_aliases=False,
        )
        if merchant is None:
            raise NotFoundError("Merchant not found")

        alias_key = normalize_merchant_key(payload.raw_pattern)
        if not alias_key:
            raise DomainValidationError("raw_pattern must contain alphanumeric characters")

        existing = await self.alias_repo.get_by_normalized_alias(user.id, alias_key)
        if existing is not None:
            if existing.merchant_id == merchant_id:
                existing.match_count += 1
                existing.confidence = max(existing.confidence, payload.confidence)
                await self.alias_repo.flush()
                await self.alias_repo.refresh(existing, attribute_names=["updated_at"])
                return _serialize_alias(existing)
            raise ConflictError("Alias pattern is already mapped to another merchant")

        alias = MerchantAlias(
            user_id=user.id,
            merchant_id=merchant.id,
            raw_pattern=payload.raw_pattern.strip()[:255],
            normalized_alias=alias_key[:255],
            source_type=payload.source_type,
            confidence=payload.confidence,
            match_count=1,
        )
        await self.alias_repo.add(alias)
        return _serialize_alias(alias)

    async def merge_merchants(
        self,
        user: User,
        *,
        target_merchant_id: uuid.UUID,
        source_merchant_id: uuid.UUID,
    ) -> MerchantResponse:
        """Merge a duplicate Merchant entity, its aliases, and transactions into target."""
        if target_merchant_id == source_merchant_id:
            raise DomainValidationError("Cannot merge a merchant into itself")

        target = await self.merchant_repo.get_by_id_for_user(
            target_merchant_id,
            user.id,
            include_aliases=True,
        )
        source = await self.merchant_repo.get_by_id_for_user(
            source_merchant_id,
            user.id,
            include_aliases=True,
        )
        if target is None or source is None:
            raise NotFoundError("Target or source merchant not found")

        await self.merchant_repo.reassign_transactions(
            user.id,
            from_merchant_id=source.id,
            to_merchant_id=target.id,
            to_canonical_name=target.canonical_name,
        )

        target.transaction_count += source.transaction_count
        if target.default_category is None and source.default_category is not None:
            target.default_category = source.default_category
            target.default_subcategory = source.default_subcategory

        target_aliases = list(target.aliases)
        existing_alias_keys = {a.normalized_alias for a in target_aliases}

        moved_aliases: list[MerchantAlias] = []
        for src_alias in list(source.aliases):
            if src_alias.normalized_alias in existing_alias_keys:
                continue
            source.aliases.remove(src_alias)
            src_alias.merchant_id = target.id
            target.aliases.append(src_alias)
            target_aliases.append(src_alias)
            moved_aliases.append(src_alias)
            existing_alias_keys.add(src_alias.normalized_alias)

        if source.normalized_key not in existing_alias_keys:
            promoted_alias = MerchantAlias(
                user_id=user.id,
                merchant_id=target.id,
                raw_pattern=source.canonical_name[:255],
                normalized_alias=source.normalized_key[:255],
                source_type="merged",
                confidence=Decimal("0.950"),
                match_count=1,
            )
            await self.alias_repo.add(promoted_alias)
            target.aliases.append(promoted_alias)
            target_aliases.append(promoted_alias)

        # Flush alias reparenting before deleting source so cascade doesn't delete moved aliases.
        await self.alias_repo.flush()
        for moved in moved_aliases:
            await self.alias_repo.refresh(moved, attribute_names=["updated_at"])
        await self.merchant_repo.delete(source)
        await self.merchant_repo.flush()
        await self.merchant_repo.refresh(target, attribute_names=["updated_at"])
        return _serialize_merchant(target, aliases=target_aliases)

    async def _refresh_alias_state(self, alias: MerchantAlias) -> None:
        """Reload DB-managed timestamps after flush/insert."""
        refresh_fn = getattr(self.alias_repo, "refresh", None)
        if callable(refresh_fn):
            await refresh_fn(alias, attribute_names=["created_at", "updated_at"])

    async def _refresh_merchant_state(self, merchant: Merchant) -> None:
        """Reload DB-managed merchant & alias timestamps after flush/insert."""
        refresh_fn = getattr(self.merchant_repo, "refresh", None)
        if callable(refresh_fn):
            await refresh_fn(merchant, attribute_names=["created_at", "updated_at"])
        alias_list = merchant.__dict__.get("aliases")
        if isinstance(alias_list, list):
            for alias in alias_list:
                await self._refresh_alias_state(alias)

    async def _record_alias_if_new(
        self,
        *,
        user_id: uuid.UUID,
        merchant: Merchant,
        raw_input: str | None,
        source_type: str | None,
        confidence: Decimal,
        increment_usage: bool,
    ) -> bool:
        """Persist a new ``MerchantAlias`` when ``raw_input`` yields an unseen pattern."""
        raw_alias_key = normalize_merchant_key(raw_input)
        if not raw_alias_key or not raw_input or raw_alias_key == merchant.normalized_key:
            return False
        existing = await self.alias_repo.get_by_normalized_alias(user_id, raw_alias_key)
        if existing is not None:
            if existing.merchant_id == merchant.id and increment_usage:
                existing.match_count += 1
                await self.alias_repo.flush()
                await self._refresh_alias_state(existing)
            return False

        alias = MerchantAlias(
            user_id=user_id,
            merchant_id=merchant.id,
            raw_pattern=raw_input.strip()[:255],
            normalized_alias=raw_alias_key[:255],
            source_type=source_type or "auto_learned",
            confidence=confidence,
            match_count=1,
        )
        await self.alias_repo.add(alias)
        await self._refresh_alias_state(alias)
        merchant.aliases = [*list(merchant.aliases), alias]
        return True

    async def resolve_merchant(
        self,
        user: User,
        payload: MerchantResolveRequest,
    ) -> MerchantResolutionResponse:
        """Identify, normalize, and optionally persist a canonical Merchant with confidence."""
        raw_input = (
            payload.raw_merchant_name.strip()
            if payload.raw_merchant_name and payload.raw_merchant_name.strip()
            else None
        )
        cleaned_name = clean_merchant_name(raw_input, fallback_text=payload.description)
        raw_alias_key = normalize_merchant_key(raw_input)
        cleaned_key = normalize_merchant_key(cleaned_name)

        if not raw_alias_key and not cleaned_key:
            return MerchantResolutionResponse(
                raw_input=raw_input,
                cleaned_name=None,
                normalized_key=None,
                confidence=Decimal("0.000"),
                match_source="unresolved",
            )

        # 1. Exact alias hit for this user
        for probe_key in (raw_alias_key, cleaned_key):
            if not probe_key:
                continue
            alias = await self.alias_repo.get_by_normalized_alias(user.id, probe_key)
            if alias is not None and alias.merchant is not None:
                merchant = alias.merchant
                if payload.increment_usage:
                    alias.match_count += 1
                    merchant.transaction_count += 1
                    await self.merchant_repo.flush()
                    await self._refresh_alias_state(alias)
                await self._refresh_merchant_state(merchant)
                confidence = Decimal("0.990") if merchant.is_user_confirmed else Decimal("0.970")
                return MerchantResolutionResponse(
                    merchant=_serialize_merchant(merchant),
                    merchant_id=merchant.id,
                    canonical_name=merchant.canonical_name,
                    raw_input=raw_input,
                    cleaned_name=cleaned_name,
                    normalized_key=merchant.normalized_key,
                    suggested_category=merchant.default_category,
                    suggested_subcategory=merchant.default_subcategory,
                    confidence=confidence,
                    match_source="user_alias",
                    alias_created=False,
                )

        # 2. Exact user canonical key match
        if cleaned_key:
            canonical_match = await self.merchant_repo.get_by_normalized_key(
                user.id,
                cleaned_key,
                include_aliases=True,
            )
            if canonical_match is not None:
                if payload.increment_usage:
                    canonical_match.transaction_count += 1
                    await self.merchant_repo.flush()
                alias_created = False
                if payload.auto_create:
                    alias_created = await self._record_alias_if_new(
                        user_id=user.id,
                        merchant=canonical_match,
                        raw_input=raw_input,
                        source_type=payload.source_type,
                        confidence=Decimal("0.950"),
                        increment_usage=payload.increment_usage,
                    )
                await self._refresh_merchant_state(canonical_match)
                return MerchantResolutionResponse(
                    merchant=_serialize_merchant(canonical_match),
                    merchant_id=canonical_match.id,
                    canonical_name=canonical_match.canonical_name,
                    raw_input=raw_input,
                    cleaned_name=cleaned_name,
                    normalized_key=canonical_match.normalized_key,
                    suggested_category=canonical_match.default_category,
                    suggested_subcategory=canonical_match.default_subcategory,
                    confidence=Decimal("0.950"),
                    match_source="user_canonical",
                    alias_created=alias_created,
                )

        # 3. Fuzzy match against existing user merchants
        existing_merchants, _ = await self.merchant_repo.list_by_user(user.id, limit=200)
        best_user_merchant: Merchant | None = None
        best_user_sim = 0.0
        probe_text = cleaned_name or raw_input
        for candidate in existing_merchants:
            sim = compute_merchant_similarity(probe_text, candidate.canonical_name)
            if sim is not None and sim > best_user_sim:
                best_user_sim = sim
                best_user_merchant = candidate

        if best_user_merchant is not None and best_user_sim >= 0.85:
            score = Decimal(str(round(best_user_sim * 0.90, 3)))
            if payload.increment_usage:
                best_user_merchant.transaction_count += 1
                await self.merchant_repo.flush()
            alias_created = False
            if payload.auto_create:
                alias_created = await self._record_alias_if_new(
                    user_id=user.id,
                    merchant=best_user_merchant,
                    raw_input=raw_input,
                    source_type=payload.source_type,
                    confidence=score,
                    increment_usage=payload.increment_usage,
                )
            await self._refresh_merchant_state(best_user_merchant)
            return MerchantResolutionResponse(
                merchant=_serialize_merchant(best_user_merchant),
                merchant_id=best_user_merchant.id,
                canonical_name=best_user_merchant.canonical_name,
                raw_input=raw_input,
                cleaned_name=cleaned_name,
                normalized_key=best_user_merchant.normalized_key,
                suggested_category=best_user_merchant.default_category,
                suggested_subcategory=best_user_merchant.default_subcategory,
                confidence=score,
                match_source="fuzzy_user_merchant",
                alias_created=alias_created,
            )

        # 4. Built-in merchant catalog resolution
        catalog_hit = _match_builtin_catalog(cleaned_name, raw_input)
        if catalog_hit is not None:
            entry, score, source_label = catalog_hit
            existing_cat_merchant = await self.merchant_repo.get_by_normalized_key(
                user.id,
                entry.normalized_key,
                include_aliases=True,
            )
            if existing_cat_merchant is not None:
                if payload.increment_usage:
                    existing_cat_merchant.transaction_count += 1
                    await self.merchant_repo.flush()
                alias_created = False
                if payload.auto_create:
                    alias_created = await self._record_alias_if_new(
                        user_id=user.id,
                        merchant=existing_cat_merchant,
                        raw_input=raw_input,
                        source_type=payload.source_type,
                        confidence=score,
                        increment_usage=payload.increment_usage,
                    )
                await self._refresh_merchant_state(existing_cat_merchant)
                return MerchantResolutionResponse(
                    merchant=_serialize_merchant(existing_cat_merchant),
                    merchant_id=existing_cat_merchant.id,
                    canonical_name=existing_cat_merchant.canonical_name,
                    raw_input=raw_input,
                    cleaned_name=cleaned_name,
                    normalized_key=existing_cat_merchant.normalized_key,
                    suggested_category=existing_cat_merchant.default_category,
                    suggested_subcategory=existing_cat_merchant.default_subcategory,
                    confidence=score,
                    match_source=source_label,
                    alias_created=alias_created,
                )

            if not payload.auto_create:
                return MerchantResolutionResponse(
                    merchant=None,
                    merchant_id=None,
                    canonical_name=entry.canonical_name,
                    raw_input=raw_input,
                    cleaned_name=cleaned_name,
                    normalized_key=entry.normalized_key,
                    suggested_category=entry.default_category,
                    suggested_subcategory=entry.default_subcategory,
                    confidence=score,
                    match_source=source_label,
                    alias_created=False,
                )

            new_merchant = Merchant(
                user_id=user.id,
                canonical_name=entry.canonical_name,
                normalized_key=entry.normalized_key,
                default_category=entry.default_category,
                default_subcategory=entry.default_subcategory,
                category_confidence=Decimal("0.900"),
                is_user_confirmed=False,
                transaction_count=1 if payload.increment_usage else 0,
            )
            new_merchant.aliases = []
            await self.merchant_repo.add(new_merchant)
            alias_created = await self._record_alias_if_new(
                user_id=user.id,
                merchant=new_merchant,
                raw_input=raw_input,
                source_type=payload.source_type,
                confidence=score,
                increment_usage=False,
            )
            await self._refresh_merchant_state(new_merchant)
            return MerchantResolutionResponse(
                merchant=_serialize_merchant(new_merchant),
                merchant_id=new_merchant.id,
                canonical_name=new_merchant.canonical_name,
                raw_input=raw_input,
                cleaned_name=cleaned_name,
                normalized_key=new_merchant.normalized_key,
                suggested_category=new_merchant.default_category,
                suggested_subcategory=new_merchant.default_subcategory,
                confidence=score,
                match_source=source_label,
                alias_created=alias_created,
            )

        # 5. Unknown merchant fallback from cleaned name
        target_name = cleaned_name or raw_input or ""
        target_key = cleaned_key or raw_alias_key
        if not payload.auto_create:
            return MerchantResolutionResponse(
                merchant=None,
                merchant_id=None,
                canonical_name=target_name,
                raw_input=raw_input,
                cleaned_name=cleaned_name,
                normalized_key=target_key,
                suggested_category=None,
                suggested_subcategory=None,
                confidence=Decimal("0.700"),
                match_source="normalized_new",
                alias_created=False,
            )

        new_merchant = Merchant(
            user_id=user.id,
            canonical_name=target_name[:160],
            normalized_key=target_key[:160],
            default_category=None,
            default_subcategory=None,
            category_confidence=Decimal("0.500"),
            is_user_confirmed=False,
            transaction_count=1 if payload.increment_usage else 0,
        )
        new_merchant.aliases = []
        await self.merchant_repo.add(new_merchant)
        alias_created = await self._record_alias_if_new(
            user_id=user.id,
            merchant=new_merchant,
            raw_input=raw_input,
            source_type=payload.source_type,
            confidence=Decimal("0.700"),
            increment_usage=False,
        )
        await self._refresh_merchant_state(new_merchant)
        return MerchantResolutionResponse(
            merchant=_serialize_merchant(new_merchant),
            merchant_id=new_merchant.id,
            canonical_name=new_merchant.canonical_name,
            raw_input=raw_input,
            cleaned_name=cleaned_name,
            normalized_key=new_merchant.normalized_key,
            suggested_category=None,
            suggested_subcategory=None,
            confidence=Decimal("0.700"),
            match_source="normalized_new",
            alias_created=alias_created,
        )

    async def resolve_transaction_merchant(
        self,
        user: User,
        transaction_id: uuid.UUID,
        *,
        apply_category_if_empty: bool = True,
    ) -> TransactionResponse:
        """Resolve and bind a canonical ``Merchant`` onto an existing ``Transaction``."""
        tx = await self.tx_repo.get_by_id_for_user(
            transaction_id,
            user.id,
            include_sources=True,
            include_account=True,
        )
        if tx is None:
            raise NotFoundError("Transaction not found")

        resolution = await self.resolve_merchant(
            user,
            MerchantResolveRequest(
                raw_merchant_name=tx.merchant_name,
                description=(tx.description or "")[:2000] or None,
                source_type="transaction",
                auto_create=True,
                increment_usage=True,
            ),
        )
        if resolution.merchant_id is not None:
            tx.merchant_id = resolution.merchant_id
        if resolution.canonical_name:
            tx.merchant_name = resolution.canonical_name
        if apply_category_if_empty and not tx.category and resolution.suggested_category:
            tx.category = resolution.suggested_category
            if not tx.subcategory and resolution.suggested_subcategory:
                tx.subcategory = resolution.suggested_subcategory

        await self.tx_repo.flush()
        await self.tx_repo.refresh(tx, attribute_names=["updated_at"])
        return _serialize_transaction(tx)
