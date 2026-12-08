"""API endpoints for FinancialAccount management and separated asset/liability summary."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.models.financial_account import AccountType
from app.schemas.account import (
    AccountBalanceSummaryResponse,
    DiscoveredAccountHintsResponse,
    FinancialAccountCreate,
    FinancialAccountListResponse,
    FinancialAccountResponse,
    FinancialAccountUpdate,
)
from app.services.account_service import AccountService

router = APIRouter()


def get_account_service(session: DbSession) -> AccountService:
    """Provide an AccountService bound to the active request DB session."""
    return AccountService(session)


AccountServiceDep = Annotated[AccountService, Depends(get_account_service)]


@router.get(
    "/summary",
    response_model=AccountBalanceSummaryResponse,
    summary="Summarize liquid assets separately from credit card liabilities",
)
async def get_balance_summary(
    current_user: CurrentUser,
    service: AccountServiceDep,
) -> AccountBalanceSummaryResponse:
    """Return aggregated liquid balances and separate credit card outstanding/limits."""
    return await service.get_balance_summary(current_user)


@router.get(
    "/discovered-hints",
    response_model=DiscoveredAccountHintsResponse,
    summary="Discover unlinked bank/card hints from ingested Gmail records",
)
async def discover_account_hints(
    current_user: CurrentUser,
    service: AccountServiceDep,
) -> DiscoveredAccountHintsResponse:
    """Group account/card last-4 hints extracted from synced emails for quick account setup."""
    return await service.discover_account_hints(current_user)


@router.get(
    "",
    response_model=FinancialAccountListResponse,
    summary="List user financial accounts",
)
async def list_accounts(
    current_user: CurrentUser,
    service: AccountServiceDep,
    account_type: Annotated[AccountType | None, Query()] = None,
    active_only: Annotated[bool, Query()] = True,
) -> FinancialAccountListResponse:
    """List accounts owned by the authenticated user."""
    return await service.list_accounts(
        current_user,
        account_type=account_type,
        active_only=active_only,
    )


@router.post(
    "",
    response_model=FinancialAccountResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a financial account",
)
async def create_account(
    payload: FinancialAccountCreate,
    current_user: CurrentUser,
    service: AccountServiceDep,
) -> FinancialAccountResponse:
    """Create a bank, cash, wallet, or credit_card account for the current user."""
    return await service.create_account(current_user, payload)


@router.get(
    "/{account_id}",
    response_model=FinancialAccountResponse,
    summary="Get a financial account by ID",
)
async def get_account(
    account_id: uuid.UUID,
    current_user: CurrentUser,
    service: AccountServiceDep,
) -> FinancialAccountResponse:
    """Retrieve one financial account belonging to the current user."""
    return await service.get_account(current_user, account_id)


@router.patch(
    "/{account_id}",
    response_model=FinancialAccountResponse,
    summary="Update a financial account",
)
async def update_account(
    account_id: uuid.UUID,
    payload: FinancialAccountUpdate,
    current_user: CurrentUser,
    service: AccountServiceDep,
) -> FinancialAccountResponse:
    """Update mutable metadata or balance on a financial account."""
    return await service.update_account(current_user, account_id, payload)
