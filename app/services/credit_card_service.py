"""Application service for CreditCard CRUD and billing-cycle calculation."""

import calendar
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.models.credit_card import CreditCard
from app.models.financial_account import AccountType, FinancialAccount
from app.models.user import User
from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.credit_card_repository import CreditCardRepository
from app.schemas.credit_card import (
    CreditCardAccountInfo,
    CreditCardCreate,
    CreditCardCycleSummaryResponse,
    CreditCardListResponse,
    CreditCardResponse,
    CreditCardUpdate,
)


@dataclass(frozen=True, slots=True)
class BillingCycleWindow:
    """Computed current billing cycle boundaries and upcoming due date."""

    as_of: date
    cycle_start: datetime
    cycle_end: datetime
    next_statement_date: date
    next_due_date: date


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """Shift ``(year, month)`` by ``delta`` months."""
    zero_based = (year * 12 + (month - 1)) + delta
    new_year, new_month_zero = divmod(zero_based, 12)
    return new_year, new_month_zero + 1


def _clamp_day_in_month(year: int, month: int, day: int) -> date:
    """Return ``date(year, month, day)`` clamped to the last day of short months."""
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_day))


def _due_date_for_statement(
    statement_date: date,
    *,
    statement_day: int,
    payment_due_day: int,
) -> date:
    """Resolve the payment due date corresponding to a given statement closing date."""
    if payment_due_day > statement_day:
        due_year, due_month = statement_date.year, statement_date.month
    else:
        due_year, due_month = _shift_month(statement_date.year, statement_date.month, 1)
    return _clamp_day_in_month(due_year, due_month, payment_due_day)


def compute_billing_cycle(
    statement_day: int,
    payment_due_day: int,
    *,
    as_of: date | None = None,
) -> BillingCycleWindow:
    """Compute the active UTC billing cycle window and next payment due date.

    Statement closing dates in short months (e.g. ``statement_day=31`` in February)
    are clamped to the last calendar day of that month.
    """
    ref_date = as_of or datetime.now(UTC).date()
    this_month_statement = _clamp_day_in_month(ref_date.year, ref_date.month, statement_day)

    if ref_date <= this_month_statement:
        next_statement_date = this_month_statement
        prev_year, prev_month = _shift_month(ref_date.year, ref_date.month, -1)
        prev_statement_date = _clamp_day_in_month(prev_year, prev_month, statement_day)
    else:
        prev_statement_date = this_month_statement
        next_year, next_month = _shift_month(ref_date.year, ref_date.month, 1)
        next_statement_date = _clamp_day_in_month(next_year, next_month, statement_day)

    cycle_start = datetime.combine(
        prev_statement_date + timedelta(days=1),
        time.min,
        tzinfo=UTC,
    )
    cycle_end = datetime.combine(
        next_statement_date,
        time(23, 59, 59, 999999),
        tzinfo=UTC,
    )

    prev_cycle_due = _due_date_for_statement(
        prev_statement_date,
        statement_day=statement_day,
        payment_due_day=payment_due_day,
    )
    if prev_cycle_due >= ref_date:
        next_due_date = prev_cycle_due
    else:
        next_due_date = _due_date_for_statement(
            next_statement_date,
            statement_day=statement_day,
            payment_due_day=payment_due_day,
        )

    return BillingCycleWindow(
        as_of=ref_date,
        cycle_start=cycle_start,
        cycle_end=cycle_end,
        next_statement_date=next_statement_date,
        next_due_date=next_due_date,
    )


def _serialize_card(card: CreditCard, *, include_account: bool = True) -> CreditCardResponse:
    """Convert a ``CreditCard`` ORM model without triggering unloaded relationships."""
    account_info: CreditCardAccountInfo | None = None
    if include_account and card.account is not None:
        account_info = CreditCardAccountInfo.model_validate(card.account)
    return CreditCardResponse(
        id=card.id,
        account_id=card.account_id,
        card_network=card.card_network,
        last_four_digits=card.last_four_digits,
        credit_limit=card.credit_limit,
        statement_day=card.statement_day,
        payment_due_day=card.payment_due_day,
        grace_period_days=card.grace_period_days,
        is_active=card.is_active,
        created_at=card.created_at,
        updated_at=card.updated_at,
        account=account_info,
    )


class CreditCardService:
    """Manages credit cards, linked card accounts, and cycle spend summaries."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the credit card service with session-bound repositories."""
        self.session = session
        self.card_repo = CreditCardRepository(session)
        self.account_repo = FinancialAccountRepository(session)

    async def create_credit_card(
        self,
        user: User,
        payload: CreditCardCreate,
    ) -> CreditCardResponse:
        """Attach a CreditCard to an existing card account or provision a new one."""
        account: FinancialAccount | None
        if payload.account_id is not None:
            account = await self.account_repo.get_by_id_for_user(
                payload.account_id,
                user.id,
                include_card=True,
            )
            if account is None:
                raise NotFoundError("Financial account not found")
            if account.account_type != AccountType.CREDIT_CARD:
                raise DomainValidationError(
                    "Credit cards can only link to accounts with account_type='credit_card'"
                )
            if account.credit_card is not None:
                raise ConflictError("A credit card is already attached to this account")
        else:
            account_name = (payload.account_name or "").strip()
            account = FinancialAccount(
                user_id=user.id,
                name=account_name,
                account_type=AccountType.CREDIT_CARD,
                institution=payload.institution.strip() if payload.institution else None,
                masked_number=f"xxxx{payload.last_four_digits}",
                currency=payload.currency,
                current_balance=payload.current_balance,
                is_active=payload.is_active,
            )
            await self.account_repo.add(account)
        card = CreditCard(
            user_id=user.id,
            account_id=account.id,
            card_network=payload.card_network,
            last_four_digits=payload.last_four_digits,
            credit_limit=payload.credit_limit,
            statement_day=payload.statement_day,
            payment_due_day=payload.payment_due_day,
            grace_period_days=payload.grace_period_days,
            is_active=payload.is_active,
        )
        card.account = account
        await self.card_repo.add(card)
        return _serialize_card(card, include_account=True)

    async def list_credit_cards(
        self,
        user: User,
        *,
        active_only: bool = True,
    ) -> CreditCardListResponse:
        """List CreditCards owned by ``user``."""
        cards = await self.card_repo.list_by_user(
            user.id,
            active_only=active_only,
            include_account=True,
        )
        items = [_serialize_card(card, include_account=True) for card in cards]
        return CreditCardListResponse(items=items, total=len(items))

    async def get_credit_card(
        self,
        user: User,
        card_id: uuid.UUID,
    ) -> CreditCardResponse:
        """Fetch a single CreditCard owned by ``user``."""
        card = await self.card_repo.get_by_id_for_user(
            card_id,
            user.id,
            include_account=True,
        )
        if card is None:
            raise NotFoundError("Credit card not found")
        return _serialize_card(card, include_account=True)

    async def update_credit_card(
        self,
        user: User,
        card_id: uuid.UUID,
        payload: CreditCardUpdate,
    ) -> CreditCardResponse:
        """Update mutable fields on a user's CreditCard."""
        card = await self.card_repo.get_by_id_for_user(
            card_id,
            user.id,
            include_account=True,
        )
        if card is None:
            raise NotFoundError("Credit card not found")

        updates = payload.model_dump(exclude_unset=True)
        if "card_network" in updates and updates["card_network"] is not None:
            card.card_network = updates["card_network"]
        if "last_four_digits" in updates and updates["last_four_digits"] is not None:
            card.last_four_digits = updates["last_four_digits"]
        if "credit_limit" in updates and updates["credit_limit"] is not None:
            card.credit_limit = updates["credit_limit"]
        if "statement_day" in updates and updates["statement_day"] is not None:
            card.statement_day = updates["statement_day"]
        if "payment_due_day" in updates and updates["payment_due_day"] is not None:
            card.payment_due_day = updates["payment_due_day"]
        if "grace_period_days" in updates:
            card.grace_period_days = updates["grace_period_days"]
        if "is_active" in updates and updates["is_active"] is not None:
            card.is_active = updates["is_active"]

        await self.card_repo.flush()
        await self.card_repo.refresh(card, attribute_names=["updated_at"])
        return _serialize_card(card, include_account=True)

    async def get_cycle_summary(
        self,
        user: User,
        card_id: uuid.UUID,
        *,
        as_of: date | None = None,
    ) -> CreditCardCycleSummaryResponse:
        """Compute current billing cycle dates, unbilled spend, and utilization."""
        card = await self.card_repo.get_by_id_for_user(
            card_id,
            user.id,
            include_account=True,
        )
        if card is None:
            raise NotFoundError("Credit card not found")

        window = compute_billing_cycle(
            card.statement_day,
            card.payment_due_day,
            as_of=as_of,
        )
        cycle_debits, cycle_credits = await self.card_repo.sum_cycle_activity(
            card.account_id,
            user.id,
            cycle_start=window.cycle_start,
            cycle_end=window.cycle_end,
        )
        net_cycle_spend = cycle_debits - cycle_credits

        current_outstanding = (
            card.account.current_balance if card.account is not None else Decimal("0.00")
        )
        effective_outstanding = max(current_outstanding, Decimal("0.00"))
        available_credit = max(card.credit_limit - effective_outstanding, Decimal("0.00"))
        utilization_percent = (
            (effective_outstanding / card.credit_limit) * Decimal("100")
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        return CreditCardCycleSummaryResponse(
            credit_card=_serialize_card(card, include_account=True),
            as_of=window.as_of,
            cycle_start=window.cycle_start,
            cycle_end=window.cycle_end,
            next_statement_date=window.next_statement_date,
            next_due_date=window.next_due_date,
            cycle_debits=cycle_debits,
            cycle_credits=cycle_credits,
            net_cycle_spend=net_cycle_spend,
            current_outstanding=current_outstanding,
            available_credit=available_credit,
            utilization_percent=utilization_percent,
        )
