"""API endpoints for Merchant identification, alias management, and merging."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.schemas.merchant import (
    MerchantAliasCreate,
    MerchantAliasResponse,
    MerchantCreate,
    MerchantListResponse,
    MerchantMergeRequest,
    MerchantResolutionResponse,
    MerchantResolveRequest,
    MerchantResponse,
    MerchantUpdate,
)
from app.services.merchant_service import MerchantService

router = APIRouter()


def get_merchant_service(session: DbSession) -> MerchantService:
    """Provide a MerchantService bound to the active request DB session."""
    return MerchantService(session)


MerchantServiceDep = Annotated[MerchantService, Depends(get_merchant_service)]


@router.get(
    "",
    response_model=MerchantListResponse,
    summary="List canonical merchants for the authenticated user",
)
async def list_merchants(
    current_user: CurrentUser,
    service: MerchantServiceDep,
    search: Annotated[str | None, Query()] = None,
    category: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> MerchantListResponse:
    """List user merchants ordered by transaction count and canonical name."""
    return await service.list_merchants(
        current_user,
        search=search,
        category=category,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=MerchantResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a canonical merchant entity",
)
async def create_merchant(
    payload: MerchantCreate,
    current_user: CurrentUser,
    service: MerchantServiceDep,
) -> MerchantResponse:
    """Register a canonical merchant with default category and optional aliases."""
    return await service.create_merchant(current_user, payload)


@router.post(
    "/resolve",
    response_model=MerchantResolutionResponse,
    summary="Resolve noisy merchant text into a canonical Merchant identity",
)
async def resolve_merchant(
    payload: MerchantResolveRequest,
    current_user: CurrentUser,
    service: MerchantServiceDep,
) -> MerchantResolutionResponse:
    """Identify merchant identity, category association, and confidence score."""
    return await service.resolve_merchant(current_user, payload)


@router.get(
    "/{merchant_id}",
    response_model=MerchantResponse,
    summary="Get a canonical merchant by ID",
)
async def get_merchant(
    merchant_id: uuid.UUID,
    current_user: CurrentUser,
    service: MerchantServiceDep,
) -> MerchantResponse:
    """Retrieve one merchant owned by the current user along with its aliases."""
    return await service.get_merchant(current_user, merchant_id)


@router.patch(
    "/{merchant_id}",
    response_model=MerchantResponse,
    summary="Update a canonical merchant or its category association",
)
async def update_merchant(
    merchant_id: uuid.UUID,
    payload: MerchantUpdate,
    current_user: CurrentUser,
    service: MerchantServiceDep,
) -> MerchantResponse:
    """Update canonical name, category mapping, or user confirmation flag."""
    return await service.update_merchant(current_user, merchant_id, payload)


@router.post(
    "/{merchant_id}/aliases",
    response_model=MerchantAliasResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Attach an alias pattern to a canonical merchant",
)
async def add_merchant_alias(
    merchant_id: uuid.UUID,
    payload: MerchantAliasCreate,
    current_user: CurrentUser,
    service: MerchantServiceDep,
) -> MerchantAliasResponse:
    """Bind a raw bank/UPI/card merchant string as an alias for future resolutions."""
    return await service.add_alias(current_user, merchant_id, payload)


@router.post(
    "/{merchant_id}/merge",
    response_model=MerchantResponse,
    summary="Merge another duplicate merchant into this canonical merchant",
)
async def merge_merchants(
    merchant_id: uuid.UUID,
    payload: MerchantMergeRequest,
    current_user: CurrentUser,
    service: MerchantServiceDep,
) -> MerchantResponse:
    """Move aliases and transactions from ``source_merchant_id`` into ``merchant_id``."""
    return await service.merge_merchants(
        current_user,
        target_merchant_id=merchant_id,
        source_merchant_id=payload.source_merchant_id,
    )
