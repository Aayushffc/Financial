"""API endpoints for canonical category taxonomy and classification previews."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.dependencies import CurrentUser, DbSession
from app.schemas.categorization import (
    CategoryTaxonomyResponse,
    TransactionCategorizationResult,
    TransactionCategorizeRequest,
)
from app.services.transaction_categorization_service import (
    TransactionCategorizationService,
    get_category_taxonomy,
)

router = APIRouter()


def get_categorization_service(session: DbSession) -> TransactionCategorizationService:
    """Provide a TransactionCategorizationService bound to the active DB session."""
    return TransactionCategorizationService(session)


CategorizationServiceDep = Annotated[
    TransactionCategorizationService,
    Depends(get_categorization_service),
]


@router.get(
    "",
    response_model=CategoryTaxonomyResponse,
    summary="List canonical transaction categories and subcategories",
)
async def list_categories(current_user: CurrentUser) -> CategoryTaxonomyResponse:
    """Return the canonical FinSight category taxonomy."""
    _ = current_user
    return get_category_taxonomy()


@router.post(
    "/classify",
    response_model=TransactionCategorizationResult,
    summary="Classify transaction metadata into a canonical category with confidence",
)
async def classify_transaction_preview(
    payload: TransactionCategorizeRequest,
    current_user: CurrentUser,
    service: CategorizationServiceDep,
) -> TransactionCategorizationResult:
    """Classify transaction attributes using deterministic rules, merchants, and optional LLM."""
    return await service.categorize_preview(current_user, payload)
