"""Application service for FinancialAccount CRUD and separated asset/liability summaries."""

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.models.financial_account import AccountType, FinancialAccount
from app.models.raw_financial_record import EmailClassification
from app.models.user import User
from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.credit_card_repository import CreditCardRepository
from app.repositories.raw_financial_record_repository import RawFinancialRecordRepository
from app.schemas.account import (
    AccountBalanceSummaryResponse,
    CreditCardBrief,
    DiscoveredAccountHint,
    DiscoveredAccountHintsResponse,
    FinancialAccountCreate,
    FinancialAccountListResponse,
    FinancialAccountResponse,
    FinancialAccountUpdate,
)

_LAST4_RE = re.compile(r"(\d{4})\b")

_INSTITUTION_PATTERNS: tuple[tuple[str, str], ...] = (
    ("hdfc", "HDFC Bank"),
    ("icici", "ICICI Bank"),
    ("sbi", "SBI"),
    ("axis", "Axis Bank"),
    ("kotak", "Kotak Mahindra Bank"),
    ("amex", "American Express"),
    ("american express", "American Express"),
    ("idfc", "IDFC FIRST Bank"),
    ("indusind", "IndusInd Bank"),
    ("yesbank", "Yes Bank"),
    ("yes bank", "Yes Bank"),
    ("federal", "Federal Bank"),
    ("citibank", "Citibank"),
    ("hsbc", "HSBC"),
    ("rbl", "RBL Bank"),
    ("aubank", "AU Small Finance Bank"),
)


def _extract_last4(raw: str | None) -> str | None:
    """Extract the trailing 4 digits from a masked account/card string."""
    if not raw:
        return None
    match = _LAST4_RE.search(raw.strip())
    return match.group(1) if match else None


def _infer_institution(sender: str | None, subject: str | None) -> str | None:
    """Infer bank or card issuer name from email sender and subject."""
    haystack = f"{sender or ''} {subject or ''}".lower()
    for needle, label in _INSTITUTION_PATTERNS:
        if needle in haystack:
            return label
    return None


@dataclass(slots=True)
class _HintAccumulator:
    """Internal aggregator for grouping extracted email account hints."""

    account_hint: str
    card_votes: int = 0
    bank_votes: int = 0
    institution: str | None = None
    currency: str = "INR"
    record_count: int = 0
    sample_subjects: list[str] = field(default_factory=list)
    latest_received_at: datetime | None = None
    latest_available_balance: Decimal | None = None

_LIQUID_ASSET_TYPES: tuple[AccountType, ...] = (
    AccountType.BANK,
    AccountType.CASH,
    AccountType.WALLET,
)


def _serialize_account(
    account: FinancialAccount,
    *,
    include_card: bool = False,
) -> FinancialAccountResponse:
    """Convert a ``FinancialAccount`` ORM instance without touching unloaded relationships."""
    card_brief: CreditCardBrief | None = None
    if include_card and account.credit_card is not None:
        card_brief = CreditCardBrief.model_validate(account.credit_card)
    return FinancialAccountResponse(
        id=account.id,
        name=account.name,
        account_type=account.account_type,
        institution=account.institution,
        masked_number=account.masked_number,
        currency=account.currency,
        current_balance=account.current_balance,
        balance_as_of=account.balance_as_of,
        is_active=account.is_active,
        created_at=account.created_at,
        updated_at=account.updated_at,
        credit_card=card_brief,
    )


class AccountService:
    """Coordinates financial account operations and liquid-vs-liability summaries."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the account service with session-bound repositories."""
        self.session = session
        self.account_repo = FinancialAccountRepository(session)
        self.card_repo = CreditCardRepository(session)
        self.raw_record_repo = RawFinancialRecordRepository(session)

    async def create_account(
        self,
        user: User,
        payload: FinancialAccountCreate,
    ) -> FinancialAccountResponse:
        """Create a new FinancialAccount owned by ``user``."""
        account = FinancialAccount(
            user_id=user.id,
            name=payload.name.strip(),
            account_type=payload.account_type,
            institution=payload.institution.strip() if payload.institution else None,
            masked_number=payload.masked_number.strip() if payload.masked_number else None,
            currency=payload.currency,
            current_balance=payload.current_balance,
            balance_as_of=payload.balance_as_of,
            is_active=payload.is_active,
        )
        await self.account_repo.add(account)
        return _serialize_account(account, include_card=False)

    async def list_accounts(
        self,
        user: User,
        *,
        account_type: AccountType | None = None,
        active_only: bool = True,
    ) -> FinancialAccountListResponse:
        """List all FinancialAccounts belonging to ``user``."""
        accounts = await self.account_repo.list_by_user(
            user.id,
            account_type=account_type,
            active_only=active_only,
            include_card=True,
        )
        items = [_serialize_account(account, include_card=True) for account in accounts]
        return FinancialAccountListResponse(items=items, total=len(items))

    async def get_account(
        self,
        user: User,
        account_id: uuid.UUID,
    ) -> FinancialAccountResponse:
        """Fetch a single FinancialAccount owned by ``user``."""
        account = await self.account_repo.get_by_id_for_user(
            account_id,
            user.id,
            include_card=True,
        )
        if account is None:
            raise NotFoundError("Financial account not found")
        return _serialize_account(account, include_card=True)

    async def update_account(
        self,
        user: User,
        account_id: uuid.UUID,
        payload: FinancialAccountUpdate,
    ) -> FinancialAccountResponse:
        """Update mutable fields on a user's FinancialAccount."""
        account = await self.account_repo.get_by_id_for_user(
            account_id,
            user.id,
            include_card=True,
        )
        if account is None:
            raise NotFoundError("Financial account not found")

        updates = payload.model_dump(exclude_unset=True)
        if "name" in updates and updates["name"] is not None:
            account.name = str(updates["name"]).strip()
        if "institution" in updates:
            inst = updates["institution"]
            account.institution = inst.strip() if isinstance(inst, str) and inst.strip() else None
        if "masked_number" in updates:
            masked = updates["masked_number"]
            account.masked_number = (
                masked.strip() if isinstance(masked, str) and masked.strip() else None
            )
        if "currency" in updates and updates["currency"] is not None:
            account.currency = updates["currency"]
        if "current_balance" in updates and updates["current_balance"] is not None:
            account.current_balance = updates["current_balance"]
        if "balance_as_of" in updates:
            account.balance_as_of = updates["balance_as_of"]
        if "is_active" in updates and updates["is_active"] is not None:
            account.is_active = updates["is_active"]

        await self.account_repo.flush()
        await self.account_repo.refresh(account, attribute_names=["updated_at"])
        return _serialize_account(account, include_card=True)

    async def get_balance_summary(self, user: User) -> AccountBalanceSummaryResponse:
        """Summarize liquid assets separately from credit card liabilities."""
        balances_by_type = await self.account_repo.sum_balances_by_type(
            user.id,
            active_only=True,
        )
        active_accounts = await self.account_repo.list_by_user(
            user.id,
            active_only=True,
            include_card=False,
        )
        active_cards = await self.card_repo.list_by_user(
            user.id,
            active_only=True,
            include_account=True,
        )

        liquid_assets_by_type: dict[str, Decimal] = {
            acc_type.value: balances_by_type.get(acc_type, Decimal("0.00"))
            for acc_type in _LIQUID_ASSET_TYPES
        }
        total_liquid_assets = sum(liquid_assets_by_type.values(), Decimal("0.00"))
        credit_card_outstanding = balances_by_type.get(
            AccountType.CREDIT_CARD,
            Decimal("0.00"),
        )

        total_credit_limit = Decimal("0.00")
        total_available_credit = Decimal("0.00")
        for card in active_cards:
            total_credit_limit += card.credit_limit
            card_balance = (
                card.account.current_balance if card.account is not None else Decimal("0.00")
            )
            outstanding = max(card_balance, Decimal("0.00"))
            total_available_credit += max(card.credit_limit - outstanding, Decimal("0.00"))

        net_position = total_liquid_assets - credit_card_outstanding
        return AccountBalanceSummaryResponse(
            liquid_assets_by_type=liquid_assets_by_type,
            total_liquid_assets=total_liquid_assets,
            credit_card_outstanding=credit_card_outstanding,
            total_credit_limit=total_credit_limit,
            total_available_credit=total_available_credit,
            net_position=net_position,
            active_account_count=len(active_accounts),
        )

    async def discover_account_hints(self, user: User) -> DiscoveredAccountHintsResponse:
        """Group extracted email account/card hints to simplify onboarding and account linking."""
        existing_accounts = await self.account_repo.list_by_user(
            user.id,
            active_only=False,
            include_card=True,
        )
        matched_by_last4: dict[str, FinancialAccount] = {}
        for acc in existing_accounts:
            card_last4 = (
                _extract_last4(acc.credit_card.last_four_digits)
                if acc.credit_card is not None
                else None
            )
            acc_last4 = _extract_last4(acc.masked_number)
            for key in (card_last4, acc_last4):
                if key and key not in matched_by_last4:
                    matched_by_last4[key] = acc

        records = await self.raw_record_repo.list_with_extracted_payload(user.id, limit=500)
        allowed_classifications = {
            EmailClassification.BANK_ALERT,
            EmailClassification.CARD_ALERT,
            EmailClassification.UPI_ALERT,
            EmailClassification.STATEMENT,
            EmailClassification.BILL_REMINDER,
            EmailClassification.SALARY,
            EmailClassification.REFUND,
        }
        promo_noise_re = re.compile(
            r"\b(?:split bills|webinar|mutual fund|valuation|retrenchment|"
            r"building a custom|newsletter|unsubscribe|try paytm|"
            r"reservation reminder|security alert|your receipt from|swiggy order|"
            r"was successfully delivered|delivered superfast|order was received|"
            r"premium payment)\b",
            re.IGNORECASE,
        )
        bank_subject_re = re.compile(
            r"\b(?:a/c|acct|account|bank|credit card|card\s+(?:no|ending|xx)|upi|"
            r"neft|imps|statement)\b",
            re.IGNORECASE,
        )
        buckets: dict[str, _HintAccumulator] = {}
        for rec in records:
            inferred_inst = _infer_institution(rec.sender_email or rec.sender, rec.subject)
            if rec.classification not in allowed_classifications and inferred_inst is None:
                continue
            subject_str = (rec.subject or "").strip()
            if promo_noise_re.search(subject_str):
                continue
            if inferred_inst is None and not bank_subject_re.search(subject_str):
                continue

            payload = rec.extracted_payload or {}
            digits = _extract_last4(
                str(payload.get("account_hint")) if payload.get("account_hint") else None
            )
            if not digits:
                continue

            hint_acc = buckets.get(digits)
            if hint_acc is None:
                hint_acc = _HintAccumulator(account_hint=digits, currency=user.default_currency)
                buckets[digits] = hint_acc

            hint_acc.record_count += 1
            is_card = (
                rec.classification == EmailClassification.CARD_ALERT
                or payload.get("payment_method") == "credit_card"
                or "credit card" in (rec.subject or "").lower()
            )
            if is_card:
                hint_acc.card_votes += 1
            else:
                hint_acc.bank_votes += 1

            if hint_acc.institution is None:
                hint_acc.institution = _infer_institution(
                    rec.sender_email or rec.sender,
                    rec.subject,
                )

            raw_curr = payload.get("currency")
            if isinstance(raw_curr, str) and len(raw_curr.strip()) == 3:
                hint_acc.currency = raw_curr.strip().upper()

            if rec.subject and len(hint_acc.sample_subjects) < 3:
                subj = rec.subject.strip()
                if subj and subj not in hint_acc.sample_subjects:
                    hint_acc.sample_subjects.append(subj)

            if hint_acc.latest_received_at is None or rec.received_at > hint_acc.latest_received_at:
                hint_acc.latest_received_at = rec.received_at
                raw_bal = payload.get("available_balance")
                if raw_bal is not None:
                    try:
                        hint_acc.latest_available_balance = Decimal(str(raw_bal))
                    except (InvalidOperation, ValueError):
                        pass

        items: list[DiscoveredAccountHint] = []
        for digits, bucket in buckets.items():
            suggested_type = (
                AccountType.CREDIT_CARD
                if bucket.card_votes > bucket.bank_votes
                else AccountType.BANK
            )
            inst_prefix = f"{bucket.institution} " if bucket.institution else ""
            suggested_name = (
                f"{inst_prefix}Card •••• {digits}".strip()
                if suggested_type == AccountType.CREDIT_CARD
                else f"{inst_prefix}XX{digits}".strip()
            )
            existing = matched_by_last4.get(digits)
            items.append(
                DiscoveredAccountHint(
                    account_hint=digits,
                    suggested_account_type=suggested_type,
                    suggested_name=suggested_name,
                    suggested_institution=bucket.institution,
                    suggested_currency=bucket.currency,
                    record_count=bucket.record_count,
                    sample_subjects=bucket.sample_subjects,
                    latest_received_at=bucket.latest_received_at,
                    latest_available_balance=bucket.latest_available_balance,
                    already_linked=existing is not None,
                    matched_account_id=existing.id if existing is not None else None,
                    matched_account_name=existing.name if existing is not None else None,
                )
            )

        items.sort(key=lambda item: (item.already_linked, -item.record_count, item.account_hint))
        unlinked_count = sum(1 for item in items if not item.already_linked)
        return DiscoveredAccountHintsResponse(
            items=items,
            total=len(items),
            unlinked_count=unlinked_count,
        )
