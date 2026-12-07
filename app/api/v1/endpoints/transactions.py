"""API endpoints for canonical Transactions and TransactionSource provenance."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.models.transaction import (
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.schemas.transaction import (
    TransactionCreate,
    TransactionCreateResponse,
    TransactionListResponse,
    TransactionResponse,
    TransactionSourceCreate,
    TransactionSourceResponse,
    TransactionUpdate,
)
from app.services.transaction_service import TransactionService

router = APIRouter()


def get_transaction_service(session: DbSession) -> TransactionService:
    """Provide a TransactionService bound to the active request DB session."""
    return TransactionService(session)


TransactionServiceDep = Annotated[TransactionService, Depends(get_transaction_service)]


@router.get(
    "",
    response_model=TransactionListResponse,
    summary="List canonical transactions",
)
async def list_transactions(
    current_user: CurrentUser,
    service: TransactionServiceDep,
    account_id: Annotated[uuid.UUID | None, Query()] = None,
    kind: Annotated[TransactionKind | None, Query()] = None,
    direction: Annotated[TransactionDirection | None, Query()] = None,
    category: Annotated[str | None, Query()] = None,
    tx_status: Annotated[TransactionStatus | None, Query(alias="status")] = None,
    start_at: Annotated[datetime | None, Query()] = None,
    end_at: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TransactionListResponse:
    """List paginated canonical transactions for the current user."""
    return await service.list_transactions(
        current_user,
        account_id=account_id,
        kind=kind,
        direction=direction,
        category=category,
        status=tx_status,
        start_at=start_at,
        end_at=end_at,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=TransactionCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a canonical transaction",
)
async def create_transaction(
    payload: TransactionCreate,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> TransactionCreateResponse:
    """Create a canonical transaction with initial provenance and duplicate hints."""
    return await service.create_transaction(current_user, payload)


@router.get(
    "/{transaction_id}",
    response_model=TransactionResponse,
    summary="Get a transaction by ID",
)
async def get_transaction(
    transaction_id: uuid.UUID,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> TransactionResponse:
    """Retrieve a single canonical transaction and its provenance sources."""
    return await service.get_transaction(current_user, transaction_id)


@router.patch(
    "/{transaction_id}",
    response_model=TransactionResponse,
    summary="Update a canonical transaction",
)
async def update_transaction(
    transaction_id: uuid.UUID,
    payload: TransactionUpdate,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> TransactionResponse:
    """Update mutable attributes on an existing canonical transaction."""
    return await service.update_transaction(current_user, transaction_id, payload)


@router.delete(
    "/{transaction_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a canonical transaction",
)
async def delete_transaction(
    transaction_id: uuid.UUID,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> None:
    """Delete a canonical transaction owned by the current user."""
    await service.delete_transaction(current_user, transaction_id)


@router.post(
    "/{transaction_id}/sources",
    response_model=TransactionSourceResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Attach a provenance source to a transaction",
)
async def attach_transaction_source(
    transaction_id: uuid.UUID,
    payload: TransactionSourceCreate,
    current_user: CurrentUser,
    service: TransactionServiceDep,
) -> TransactionSourceResponse:
    """Attach another email, statement line, or manual source to an existing transaction."""
    return await service.attach_source(current_user, transaction_id, payload)
