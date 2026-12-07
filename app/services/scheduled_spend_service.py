"""Application service for recurring transaction detection, rules, and forecasting."""

import calendar
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from statistics import median

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.models.scheduled_spend import RecurrenceFrequency, RecurringPatternKind, ScheduledSpend
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
)
from app.models.user import User
from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.merchant_repository import MerchantRepository
from app.repositories.scheduled_spend_repository import ScheduledSpendRepository
from app.repositories.transaction_repository import TransactionRepository
from app.schemas.scheduled_spend import (
    DetectedRecurringPattern,
    ExpectedRecurringTransaction,
    RecurringDetectionRequest,
    RecurringDetectionResponse,
    RecurringForecastResponse,
    ScheduledSpendCreate,
    ScheduledSpendListResponse,
    ScheduledSpendResponse,
    ScheduledSpendUpdate,
)
from app.services.merchant_service import normalize_merchant_key
from app.services.transaction_normalization_service import clean_merchant_name

_TEMPORAL_TOKENS_RE = re.compile(
    r"\b(?:"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
    r"20\d{2}|q[1-4]|\d{1,2}(?:st|nd|rd|th)?"
    r")\b",
    re.IGNORECASE,
)

_SUBSCRIPTION_HINTS: tuple[str, ...] = (
    "netflix",
    "spotify",
    "hotstar",
    "prime",
    "youtube",
    "icloud",
    "apple",
    "subscription",
    "membership",
    "gym",
    "patreon",
    "chatgpt",
    "openai",
)
_RENT_HINTS: tuple[str, ...] = ("rent", "landlord", "lease", "nobroker", "hostel", "pg rent")
_SALARY_HINTS: tuple[str, ...] = ("salary", "payroll", "stipend", "paycheck", "wages")
_EMI_HINTS: tuple[str, ...] = ("emi", "loan", "installment", "bajaj finance", "mortgage")
_UTILITY_HINTS: tuple[str, ...] = (
    "electricity",
    "bescom",
    "power",
    "water",
    "gas",
    "broadband",
    "wifi",
    "fiber",
    "airtel",
    "jio",
    "postpaid",
    "prepaid",
    "utility",
    "maintenance",
)


def _strip_temporal_tokens(text: str) -> str:
    """Remove month names, years, and day tokens so recurring narrations group cleanly."""
    cleaned = _TEMPORAL_TOKENS_RE.sub(" ", text)
    cleaned = re.sub(r"[^a-zA-Z0-9\s]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _advance_date(anchor: date, frequency: RecurrenceFrequency, steps: int = 1) -> date:
    """Advance ``anchor`` by ``steps`` recurrence intervals, clamping short months."""
    if frequency == RecurrenceFrequency.WEEKLY:
        return anchor + timedelta(days=7 * steps)
    if frequency == RecurrenceFrequency.MONTHLY:
        month_delta = steps
    elif frequency == RecurrenceFrequency.QUARTERLY:
        month_delta = 3 * steps
    elif frequency == RecurrenceFrequency.YEARLY:
        month_delta = 12 * steps
    else:
        return anchor

    zero_based = (anchor.year * 12 + (anchor.month - 1)) + month_delta
    target_year, target_month_zero = divmod(zero_based, 12)
    target_month = target_month_zero + 1
    last_day = calendar.monthrange(target_year, target_month)[1]
    return date(target_year, target_month, min(anchor.day, last_day))


def _compute_next_due_date(
    last_occurred: date,
    frequency: RecurrenceFrequency,
    *,
    as_of: date,
) -> date:
    """Project the next expected occurrence date on or after ``as_of``."""
    if frequency == RecurrenceFrequency.ONE_TIME:
        return last_occurred
    candidate = _advance_date(last_occurred, frequency, 1)
    guard = 0
    while candidate < as_of and guard < 120:
        candidate = _advance_date(candidate, frequency, 1)
        guard += 1
    return candidate


def _infer_frequency(gaps: list[int]) -> tuple[RecurrenceFrequency, int] | None:
    """Infer recurrence frequency and max gap deviation in days, or None if irregular."""
    if not gaps:
        return None
    med = float(median(gaps))
    max_dev = max(abs(g - round(med)) for g in gaps)

    if 5.0 <= med <= 9.0 and max_dev <= 3:
        return RecurrenceFrequency.WEEKLY, max_dev
    if 25.0 <= med <= 35.0 and max_dev <= 6:
        return RecurrenceFrequency.MONTHLY, max_dev
    if 80.0 <= med <= 100.0 and max_dev <= 10:
        return RecurrenceFrequency.QUARTERLY, max_dev
    if 350.0 <= med <= 380.0 and max_dev <= 15:
        return RecurrenceFrequency.YEARLY, max_dev
    return None


def _classify_pattern_kind(txs: list[Transaction]) -> tuple[RecurringPatternKind, str]:
    """Determine ``RecurringPatternKind`` and fallback category from group transactions."""
    latest = txs[-1]
    merchant_and_desc = " ".join(
        part
        for tx in txs
        for part in (tx.merchant_name or "", tx.description or "")
        if part
    ).lower()

    if latest.direction == TransactionDirection.CREDIT:
        if (
            latest.kind == TransactionKind.INCOME
            or any(tok in merchant_and_desc for tok in _SALARY_HINTS)
            or latest.category == "Salary and income"
        ):
            return RecurringPatternKind.SALARY, latest.category or "Salary and income"
        return RecurringPatternKind.OTHER, latest.category or "Salary and income"

    if any(tok in merchant_and_desc for tok in _EMI_HINTS):
        return RecurringPatternKind.EMI, latest.category or "Rent and utilities"
    if any(tok in merchant_and_desc for tok in _UTILITY_HINTS):
        return RecurringPatternKind.UTILITY, latest.category or "Rent and utilities"
    if any(tok in merchant_and_desc for tok in _RENT_HINTS):
        return RecurringPatternKind.RENT, latest.category or "Rent and utilities"
    if (
        any(tok in merchant_and_desc for tok in _SUBSCRIPTION_HINTS)
        or latest.category == "Entertainment"
    ):
        return RecurringPatternKind.SUBSCRIPTION, latest.category or "Entertainment"
    if latest.category == "Rent and utilities":
        return RecurringPatternKind.UTILITY, latest.category
    return RecurringPatternKind.OTHER, latest.category or "Shopping"


def _group_identity(tx: Transaction) -> tuple[str, str]:
    """Return ``(pattern_key_suffix, display_name)`` for grouping recurring transactions."""
    if tx.merchant_id is not None:
        display = tx.merchant_name or _strip_temporal_tokens(tx.description) or "Recurring"
        return f"m:{tx.merchant_id}", display[:140]

    cleaned_merchant = clean_merchant_name(tx.merchant_name, fallback_text=tx.description)
    if cleaned_merchant:
        m_key = normalize_merchant_key(cleaned_merchant)
        if m_key:
            return f"n:{m_key}", cleaned_merchant[:140]

    stripped_desc = _strip_temporal_tokens(tx.description)
    desc_key = normalize_merchant_key(stripped_desc)
    if desc_key:
        return f"d:{desc_key}", (stripped_desc.title() or "Recurring")[:140]
    return f"tx:{tx.id}", (tx.description or "Recurring")[:140]


def _serialize_scheduled_spend(rule: ScheduledSpend) -> ScheduledSpendResponse:
    """Serialize a ``ScheduledSpend`` ORM instance."""
    return ScheduledSpendResponse(
        id=rule.id,
        account_id=rule.account_id,
        merchant_id=rule.merchant_id,
        name=rule.name,
        pattern_key=rule.pattern_key,
        pattern_kind=rule.pattern_kind,
        direction=rule.direction,
        category=rule.category,
        expected_amount=rule.expected_amount,
        amount_tolerance_pct=rule.amount_tolerance_pct,
        currency=rule.currency,
        frequency=rule.frequency,
        last_occurred_on=rule.last_occurred_on,
        next_due_date=rule.next_due_date,
        occurrence_count=rule.occurrence_count,
        confidence=rule.confidence,
        auto_pay=rule.auto_pay,
        is_detected=rule.is_detected,
        is_active=rule.is_active,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


class ScheduledSpendService:
    """Detects recurring financial patterns, manages rules, and forecasts cashflow."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the recurring spend service with session-bound repositories."""
        self.session = session
        self.scheduled_repo = ScheduledSpendRepository(session)
        self.tx_repo = TransactionRepository(session)
        self.account_repo = FinancialAccountRepository(session)
        self.merchant_repo = MerchantRepository(session)

    async def _validate_optional_targets(
        self,
        user_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None,
        merchant_id: uuid.UUID | None,
    ) -> None:
        """Verify optional account and merchant FKs belong to ``user_id``."""
        if account_id is not None:
            account = await self.account_repo.get_by_id_for_user(
                account_id,
                user_id,
                include_card=False,
            )
            if account is None:
                raise NotFoundError("Financial account not found")
        if merchant_id is not None:
            merchant = await self.merchant_repo.get_by_id_for_user(
                merchant_id,
                user_id,
                include_aliases=False,
            )
            if merchant is None:
                raise NotFoundError("Merchant not found")

    async def create_rule(
        self,
        user: User,
        payload: ScheduledSpendCreate,
    ) -> ScheduledSpendResponse:
        """Manually create a ScheduledSpend recurring rule."""
        await self._validate_optional_targets(
            user.id,
            account_id=payload.account_id,
            merchant_id=payload.merchant_id,
        )
        name = payload.name.strip()
        pattern_key = (
            f"manual:{payload.direction.value}:{normalize_merchant_key(name)}:"
            f"{payload.frequency.value}:{payload.currency}"
        )[:180]
        existing = await self.scheduled_repo.get_by_pattern_key(user.id, pattern_key)
        if existing is not None:
            raise ConflictError("An equivalent recurring rule already exists")

        rule = ScheduledSpend(
            user_id=user.id,
            account_id=payload.account_id,
            merchant_id=payload.merchant_id,
            name=name,
            pattern_key=pattern_key,
            pattern_kind=payload.pattern_kind,
            direction=payload.direction,
            category=payload.category.strip(),
            expected_amount=payload.expected_amount,
            amount_tolerance_pct=payload.amount_tolerance_pct,
            currency=payload.currency,
            frequency=payload.frequency,
            last_occurred_on=payload.last_occurred_on,
            next_due_date=payload.next_due_date,
            occurrence_count=1 if payload.last_occurred_on else 0,
            confidence=Decimal("1.000"),
            auto_pay=payload.auto_pay,
            is_detected=False,
            is_active=payload.is_active,
        )
        await self.scheduled_repo.add(rule)
        return _serialize_scheduled_spend(rule)

    async def list_rules(
        self,
        user: User,
        *,
        pattern_kind: RecurringPatternKind | None = None,
        frequency: RecurrenceFrequency | None = None,
        active_only: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> ScheduledSpendListResponse:
        """List recurring rules owned by ``user``."""
        rows, total = await self.scheduled_repo.list_by_user(
            user.id,
            pattern_kind=pattern_kind,
            frequency=frequency,
            active_only=active_only,
            limit=limit,
            offset=offset,
        )
        return ScheduledSpendListResponse(
            items=[_serialize_scheduled_spend(row) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def get_rule(
        self,
        user: User,
        rule_id: uuid.UUID,
    ) -> ScheduledSpendResponse:
        """Fetch one ScheduledSpend rule owned by ``user``."""
        rule = await self.scheduled_repo.get_by_id_for_user(rule_id, user.id)
        if rule is None:
            raise NotFoundError("Recurring rule not found")
        return _serialize_scheduled_spend(rule)

    async def update_rule(
        self,
        user: User,
        rule_id: uuid.UUID,
        payload: ScheduledSpendUpdate,
    ) -> ScheduledSpendResponse:
        """Update mutable fields on a user's ScheduledSpend rule."""
        rule = await self.scheduled_repo.get_by_id_for_user(rule_id, user.id)
        if rule is None:
            raise NotFoundError("Recurring rule not found")

        updates = payload.model_dump(exclude_unset=True)
        if "account_id" in updates:
            await self._validate_optional_targets(
                user.id,
                account_id=updates["account_id"],
                merchant_id=None,
            )
            rule.account_id = updates["account_id"]

        for field_name in (
            "pattern_kind",
            "direction",
            "expected_amount",
            "amount_tolerance_pct",
            "frequency",
            "next_due_date",
            "auto_pay",
            "is_active",
        ):
            if field_name in updates and updates[field_name] is not None:
                setattr(rule, field_name, updates[field_name])

        if "name" in updates and updates["name"] is not None:
            cleaned_name = str(updates["name"]).strip()
            if not cleaned_name:
                raise DomainValidationError("name cannot be blank")
            rule.name = cleaned_name
        if "category" in updates and updates["category"] is not None:
            rule.category = str(updates["category"]).strip()

        await self.scheduled_repo.flush()
        await self.scheduled_repo.refresh(rule, attribute_names=["updated_at"])
        return _serialize_scheduled_spend(rule)

    async def delete_rule(
        self,
        user: User,
        rule_id: uuid.UUID,
    ) -> None:
        """Delete a ScheduledSpend rule owned by ``user``."""
        rule = await self.scheduled_repo.get_by_id_for_user(rule_id, user.id)
        if rule is None:
            raise NotFoundError("Recurring rule not found")
        await self.scheduled_repo.delete(rule)

    async def detect_recurring_transactions(
        self,
        user: User,
        payload: RecurringDetectionRequest,
    ) -> RecurringDetectionResponse:
        """Detect subscriptions, rent, salary, EMIs, and utility bills from history."""
        ref_date = payload.as_of or datetime.now(UTC).date()
        rows, _ = await self.tx_repo.list_by_user(
            user.id,
            account_id=payload.account_id,
            limit=1000,
            offset=0,
        )

        excluded_kinds = (
            TransactionKind.TRANSFER,
            TransactionKind.CARD_PAYMENT,
            TransactionKind.REFUND,
        )
        eligible = [tx for tx in rows if tx.kind not in excluded_kinds]

        grouped: dict[tuple[TransactionDirection, str, str], tuple[str, list[Transaction]]] = {}
        for tx in eligible:
            suffix, display_name = _group_identity(tx)
            group_id = (tx.direction, suffix, tx.currency)
            if group_id not in grouped:
                grouped[group_id] = (display_name, [tx])
            else:
                grouped[group_id][1].append(tx)

        detected_patterns: list[DetectedRecurringPattern] = []
        created_rules = 0
        updated_rules = 0

        for (direction, suffix, currency), (display_name, txs) in grouped.items():
            ordered = sorted(txs, key=lambda item: item.occurred_at)
            if len(ordered) < payload.min_occurrences:
                continue

            # Collapse duplicate same-day events so we compute day-level cadence gaps accurately.
            unique_days: list[date] = []
            for tx in ordered:
                d = tx.occurred_at.date()
                if not unique_days or d != unique_days[-1]:
                    unique_days.append(d)
            if len(unique_days) < payload.min_occurrences:
                continue

            gaps = [(unique_days[i + 1] - unique_days[i]).days for i in range(len(unique_days) - 1)]
            freq_result = _infer_frequency(gaps)
            if freq_result is None:
                continue
            frequency, max_gap_dev = freq_result

            pattern_kind, category = _classify_pattern_kind(ordered)
            amounts = [float(tx.amount) for tx in ordered]
            med_amount_float = float(median(amounts))
            if med_amount_float <= 0:
                continue
            max_amount_spread = max(abs(a - med_amount_float) / med_amount_float for a in amounts)
            allowed_spread = 0.45 if pattern_kind == RecurringPatternKind.UTILITY else 0.25
            if max_amount_spread > allowed_spread:
                continue

            expected_amount = Decimal(str(med_amount_float)).quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            )
            tolerance_pct = (
                Decimal("25.00")
                if pattern_kind == RecurringPatternKind.UTILITY
                else Decimal("10.00")
            )

            score = Decimal("0.750")
            if len(unique_days) >= 5:
                score += Decimal("0.120")
            elif len(unique_days) >= 3:
                score += Decimal("0.080")
            if max_gap_dev <= 2:
                score += Decimal("0.070")
            elif max_gap_dev <= 4:
                score += Decimal("0.030")
            if max_amount_spread <= 0.02:
                score += Decimal("0.040")
            confidence = min(score, Decimal("0.980")).quantize(Decimal("0.001"))

            last_on = unique_days[-1]
            next_due = _compute_next_due_date(last_on, frequency, as_of=ref_date)
            latest_tx = ordered[-1]
            auto_pay = (
                any(tx.payment_method == PaymentMethod.AUTO_DEBIT for tx in ordered)
                or pattern_kind in (RecurringPatternKind.SUBSCRIPTION, RecurringPatternKind.EMI)
            )
            pattern_key = f"detected:{direction.value}:{suffix}:{frequency.value}:{currency}"[:180]

            scheduled_spend_id: uuid.UUID | None = None
            if payload.persist:
                existing = await self.scheduled_repo.get_by_pattern_key(user.id, pattern_key)
                if existing is not None:
                    existing.name = display_name
                    existing.pattern_kind = pattern_kind
                    existing.category = category
                    existing.expected_amount = expected_amount
                    existing.amount_tolerance_pct = tolerance_pct
                    existing.last_occurred_on = last_on
                    existing.next_due_date = next_due
                    existing.occurrence_count = len(ordered)
                    existing.confidence = confidence
                    existing.auto_pay = auto_pay
                    existing.is_active = True
                    if latest_tx.account_id is not None:
                        existing.account_id = latest_tx.account_id
                    if latest_tx.merchant_id is not None:
                        existing.merchant_id = latest_tx.merchant_id
                    await self.scheduled_repo.flush()
                    scheduled_spend_id = existing.id
                    updated_rules += 1
                else:
                    created = ScheduledSpend(
                        user_id=user.id,
                        account_id=latest_tx.account_id,
                        merchant_id=latest_tx.merchant_id,
                        name=display_name,
                        pattern_key=pattern_key,
                        pattern_kind=pattern_kind,
                        direction=direction,
                        category=category,
                        expected_amount=expected_amount,
                        amount_tolerance_pct=tolerance_pct,
                        currency=currency,
                        frequency=frequency,
                        last_occurred_on=last_on,
                        next_due_date=next_due,
                        occurrence_count=len(ordered),
                        confidence=confidence,
                        auto_pay=auto_pay,
                        is_detected=True,
                        is_active=True,
                    )
                    await self.scheduled_repo.add(created)
                    scheduled_spend_id = created.id
                    created_rules += 1

            detected_patterns.append(
                DetectedRecurringPattern(
                    name=display_name,
                    pattern_key=pattern_key,
                    pattern_kind=pattern_kind,
                    direction=direction,
                    category=category,
                    expected_amount=expected_amount,
                    currency=currency,
                    frequency=frequency,
                    occurrence_count=len(ordered),
                    last_occurred_on=last_on,
                    next_due_date=next_due,
                    confidence=confidence,
                    auto_pay=auto_pay,
                    merchant_id=latest_tx.merchant_id,
                    account_id=latest_tx.account_id,
                    scheduled_spend_id=scheduled_spend_id,
                )
            )

        detected_patterns.sort(key=lambda p: (p.next_due_date, p.name))
        return RecurringDetectionResponse(
            scanned_transactions=len(eligible),
            patterns_detected=len(detected_patterns),
            created_rules=created_rules,
            updated_rules=updated_rules,
            patterns=detected_patterns,
        )

    async def forecast_upcoming(
        self,
        user: User,
        *,
        horizon_days: int = 30,
        as_of: date | None = None,
    ) -> RecurringForecastResponse:
        """Project expected recurring inflows/outflows over ``[as_of, as_of + horizon_days]``."""
        ref_date = as_of or datetime.now(UTC).date()
        horizon_end = ref_date + timedelta(days=horizon_days)
        rules, _ = await self.scheduled_repo.list_by_user(
            user.id,
            active_only=True,
            limit=500,
            offset=0,
        )

        items: list[ExpectedRecurringTransaction] = []
        inflows = Decimal("0.00")
        outflows = Decimal("0.00")

        for rule in rules:
            due = rule.next_due_date
            if due < ref_date and rule.frequency != RecurrenceFrequency.ONE_TIME:
                due = _compute_next_due_date(due, rule.frequency, as_of=ref_date)

            guard = 0
            while ref_date <= due <= horizon_end and guard < 60:
                items.append(
                    ExpectedRecurringTransaction(
                        scheduled_spend_id=rule.id,
                        name=rule.name,
                        pattern_kind=rule.pattern_kind,
                        direction=rule.direction,
                        category=rule.category,
                        expected_amount=rule.expected_amount,
                        currency=rule.currency,
                        expected_date=due,
                        frequency=rule.frequency,
                        auto_pay=rule.auto_pay,
                        confidence=rule.confidence,
                    )
                )
                if rule.direction == TransactionDirection.CREDIT:
                    inflows += rule.expected_amount
                else:
                    outflows += rule.expected_amount

                if rule.frequency == RecurrenceFrequency.ONE_TIME:
                    break
                due = _advance_date(due, rule.frequency, 1)
                guard += 1

        items.sort(key=lambda item: (item.expected_date, item.name))
        return RecurringForecastResponse(
            as_of=ref_date,
            horizon_end=horizon_end,
            total_expected_inflows=inflows,
            total_expected_outflows=outflows,
            net_projected_cashflow=inflows - outflows,
            items=items,
        )
