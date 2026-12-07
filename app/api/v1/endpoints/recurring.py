"""API endpoints for recurring transaction detection, rules, and cashflow forecasting."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.models.scheduled_spend import RecurrenceFrequency, RecurringPatternKind
from app.schemas.scheduled_spend import (
    RecurringDetectionRequest,
    RecurringDetectionResponse,
    RecurringForecastResponse,
    ScheduledSpendCreate,
    ScheduledSpendListResponse,
    ScheduledSpendResponse,
    ScheduledSpendUpdate,
)
from app.services.scheduled_spend_service import ScheduledSpendService

router = APIRouter()


def get_scheduled_spend_service(session: DbSession) -> ScheduledSpendService:
    """Provide a ScheduledSpendService bound to the active request DB session."""
    return ScheduledSpendService(session)


ScheduledSpendServiceDep = Annotated[
    ScheduledSpendService,
    Depends(get_scheduled_spend_service),
]


@router.get(
    "",
    response_model=ScheduledSpendListResponse,
    summary="List detected and manual recurring transaction rules",
)
async def list_recurring_rules(
    current_user: CurrentUser,
    service: ScheduledSpendServiceDep,
    pattern_kind: Annotated[RecurringPatternKind | None, Query()] = None,
    frequency: Annotated[RecurrenceFrequency | None, Query()] = None,
    active_only: Annotated[bool, Query()] = True,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ScheduledSpendListResponse:
    """List recurring subscriptions, rent, salary, EMI, and utility rules."""
    return await service.list_rules(
        current_user,
        pattern_kind=pattern_kind,
        frequency=frequency,
        active_only=active_only,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=ScheduledSpendResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a manual recurring transaction rule",
)
async def create_recurring_rule(
    payload: ScheduledSpendCreate,
    current_user: CurrentUser,
    service: ScheduledSpendServiceDep,
) -> ScheduledSpendResponse:
    """Register a manual recurring expense or expected income rule."""
    return await service.create_rule(current_user, payload)


@router.post(
    "/detect",
    response_model=RecurringDetectionResponse,
    summary="Scan historical transactions to detect recurring patterns",
)
async def detect_recurring_transactions(
    payload: RecurringDetectionRequest,
    current_user: CurrentUser,
    service: ScheduledSpendServiceDep,
) -> RecurringDetectionResponse:
    """Identify subscriptions, rent, salary deposits, EMIs, and utility bills."""
    return await service.detect_recurring_transactions(current_user, payload)


@router.get(
    "/forecast",
    response_model=RecurringForecastResponse,
    summary="Forecast expected upcoming recurring inflows and outflows",
)
async def forecast_recurring_transactions(
    current_user: CurrentUser,
    service: ScheduledSpendServiceDep,
    horizon_days: Annotated[int, Query(ge=1, le=365)] = 30,
    as_of: Annotated[date | None, Query()] = None,
) -> RecurringForecastResponse:
    """Project upcoming recurring transactions over the requested horizon."""
    return await service.forecast_upcoming(
        current_user,
        horizon_days=horizon_days,
        as_of=as_of,
    )


@router.get(
    "/{rule_id}",
    response_model=ScheduledSpendResponse,
    summary="Get a recurring rule by ID",
)
async def get_recurring_rule(
    rule_id: uuid.UUID,
    current_user: CurrentUser,
    service: ScheduledSpendServiceDep,
) -> ScheduledSpendResponse:
    """Retrieve one recurring transaction rule owned by the current user."""
    return await service.get_rule(current_user, rule_id)


@router.patch(
    "/{rule_id}",
    response_model=ScheduledSpendResponse,
    summary="Update a recurring transaction rule",
)
async def update_recurring_rule(
    rule_id: uuid.UUID,
    payload: ScheduledSpendUpdate,
    current_user: CurrentUser,
    service: ScheduledSpendServiceDep,
) -> ScheduledSpendResponse:
    """Update expected amount, frequency, due date, or active flag on a rule."""
    return await service.update_rule(current_user, rule_id, payload)


@router.delete(
    "/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a recurring transaction rule",
)
async def delete_recurring_rule(
    rule_id: uuid.UUID,
    current_user: CurrentUser,
    service: ScheduledSpendServiceDep,
) -> None:
    """Delete a recurring transaction rule owned by the current user."""
    await service.delete_rule(current_user, rule_id)
