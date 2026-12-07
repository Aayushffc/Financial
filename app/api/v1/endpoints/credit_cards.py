"""API endpoints for CreditCard management and billing-cycle summaries."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.schemas.credit_card import (
    CreditCardCreate,
    CreditCardCycleSummaryResponse,
    CreditCardListResponse,
    CreditCardResponse,
    CreditCardUpdate,
)
from app.services.credit_card_service import CreditCardService

router = APIRouter()


def get_credit_card_service(session: DbSession) -> CreditCardService:
    """Provide a CreditCardService bound to the active request DB session."""
    return CreditCardService(session)


CreditCardServiceDep = Annotated[CreditCardService, Depends(get_credit_card_service)]


@router.get(
    "",
    response_model=CreditCardListResponse,
    summary="List user credit cards",
)
async def list_credit_cards(
    current_user: CurrentUser,
    service: CreditCardServiceDep,
    active_only: Annotated[bool, Query()] = True,
) -> CreditCardListResponse:
    """List credit cards owned by the authenticated user."""
    return await service.list_credit_cards(current_user, active_only=active_only)


@router.post(
    "",
    response_model=CreditCardResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a credit card and link or provision its FinancialAccount",
)
async def create_credit_card(
    payload: CreditCardCreate,
    current_user: CurrentUser,
    service: CreditCardServiceDep,
) -> CreditCardResponse:
    """Attach a CreditCard to an existing credit_card account or create both."""
    return await service.create_credit_card(current_user, payload)


@router.get(
    "/{card_id}",
    response_model=CreditCardResponse,
    summary="Get a credit card by ID",
)
async def get_credit_card(
    card_id: uuid.UUID,
    current_user: CurrentUser,
    service: CreditCardServiceDep,
) -> CreditCardResponse:
    """Retrieve one credit card belonging to the current user."""
    return await service.get_credit_card(current_user, card_id)


@router.patch(
    "/{card_id}",
    response_model=CreditCardResponse,
    summary="Update a credit card",
)
async def update_credit_card(
    card_id: uuid.UUID,
    payload: CreditCardUpdate,
    current_user: CurrentUser,
    service: CreditCardServiceDep,
) -> CreditCardResponse:
    """Update credit limit, billing days, or active state on a credit card."""
    return await service.update_credit_card(current_user, card_id, payload)


@router.get(
    "/{card_id}/cycle",
    response_model=CreditCardCycleSummaryResponse,
    summary="Get current billing cycle spend, due date, and utilization",
)
async def get_credit_card_cycle(
    card_id: uuid.UUID,
    current_user: CurrentUser,
    service: CreditCardServiceDep,
    as_of: Annotated[date | None, Query()] = None,
) -> CreditCardCycleSummaryResponse:
    """Compute active billing cycle dates, spend, available credit, and next due date."""
    return await service.get_cycle_summary(current_user, card_id, as_of=as_of)
