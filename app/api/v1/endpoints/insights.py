"""API endpoints for Financial Dashboard analytics and backend-verified observations."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.dependencies import CurrentUser, DbSession
from app.schemas.insights import DashboardOverviewResponse
from app.services.insights_service import InsightsService

router = APIRouter()


def get_insights_service(session: DbSession) -> InsightsService:
    """Provide an InsightsService bound to the active request DB session."""
    return InsightsService(session)


InsightsServiceDep = Annotated[InsightsService, Depends(get_insights_service)]


@router.get(
    "/dashboard",
    response_model=DashboardOverviewResponse,
    summary="Get SQL-backed dashboard summary, cashflow trends, categories, and observations",
)
async def get_dashboard_overview(
    current_user: CurrentUser,
    service: InsightsServiceDep,
    months: Annotated[int, Query(ge=1, le=12)] = 6,
) -> DashboardOverviewResponse:
    """Aggregate balances, monthly cashflow trends, categories, sync state, and insights."""
    return await service.get_dashboard_overview(current_user, months=months)
