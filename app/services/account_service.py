"""Application service for FinancialAccount CRUD and separated asset/liability summaries."""

import uuid
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.models.financial_account import AccountType, FinancialAccount
from app.models.user import User
from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.credit_card_repository import CreditCardRepository
from app.schemas.account import (
    AccountBalanceSummaryResponse,
    CreditCardBrief,
    FinancialAccountCreate,
    FinancialAccountListResponse,
    FinancialAccountResponse,
    FinancialAccountUpdate,
)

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
