"""API endpoints for paired internal Transfers, card bill settlements, and reversals."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.models.transfer import TransferStatus, TransferType
from app.schemas.transfer import (
    TransferCreate,
    TransferListResponse,
    TransferResponse,
    TransferReverseRequest,
)
from app.services.transfer_service import TransferService

router = APIRouter()


def get_transfer_service(session: DbSession) -> TransferService:
    """Provide a TransferService bound to the active request DB session."""
    return TransferService(session)


TransferServiceDep = Annotated[TransferService, Depends(get_transfer_service)]


@router.get(
    "",
    response_model=TransferListResponse,
    summary="List internal transfers and card bill settlements",
)
async def list_transfers(
    current_user: CurrentUser,
    service: TransferServiceDep,
    transfer_type: Annotated[TransferType | None, Query()] = None,
    tx_status: Annotated[TransferStatus | None, Query(alias="status")] = None,
    account_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TransferListResponse:
    """Return paginated transfers owned by the authenticated user."""
    return await service.list_transfers(
        current_user,
        transfer_type=transfer_type,
        status=tx_status,
        account_id=account_id,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=TransferResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a paired transfer between two user-owned accounts",
)
async def create_transfer(
    payload: TransferCreate,
    current_user: CurrentUser,
    service: TransferServiceDep,
) -> TransferResponse:
    """Create a paired debit/credit transfer or card bill settlement with zero expense impact."""
    return await service.create_transfer(current_user, payload)


@router.get(
    "/{transfer_id}",
    response_model=TransferResponse,
    summary="Get a transfer by ID",
)
async def get_transfer(
    transfer_id: uuid.UUID,
    current_user: CurrentUser,
    service: TransferServiceDep,
) -> TransferResponse:
    """Retrieve a single transfer owned by the current user."""
    return await service.get_transfer(current_user, transfer_id)


@router.post(
    "/{transfer_id}/reverse",
    response_model=TransferResponse,
    summary="Reverse an internal transfer using compensating ledger entries",
)
async def reverse_transfer(
    transfer_id: uuid.UUID,
    current_user: CurrentUser,
    service: TransferServiceDep,
    payload: TransferReverseRequest | None = None,
) -> TransferResponse:
    """Post compensating reversal transactions while keeping original history intact."""
    return await service.reverse_transfer(current_user, transfer_id, payload)
