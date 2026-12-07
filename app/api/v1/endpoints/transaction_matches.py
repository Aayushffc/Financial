"""API endpoints for TransactionMatch evaluation and reconciliation review."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.models.transaction_match import MatchStatus
from app.schemas.transaction_match import (
    CandidateMatchEvaluateRequest,
    CandidateMatchEvaluateResponse,
    DuplicateScanRequest,
    DuplicateScanResponse,
    MatchDecisionRequest,
    MatchReviewQueueResponse,
    PendingToSettledScanRequest,
    PendingToSettledScanResponse,
    RefundMatchRequest,
    RefundMatchScanResponse,
    TransactionMatchCreate,
    TransactionMatchListResponse,
    TransactionMatchResponse,
)
from app.services.transaction_match_service import TransactionMatchService

router = APIRouter()


def get_transaction_match_service(session: DbSession) -> TransactionMatchService:
    """Provide a TransactionMatchService bound to the active request DB session."""
    return TransactionMatchService(session)


TransactionMatchServiceDep = Annotated[
    TransactionMatchService,
    Depends(get_transaction_match_service),
]


@router.get(
    "",
    response_model=TransactionMatchListResponse,
    summary="List transaction reconciliation matches",
)
async def list_matches(
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
    match_status: Annotated[MatchStatus | None, Query(alias="status")] = None,
    transaction_id: Annotated[uuid.UUID | None, Query()] = None,
    statement_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TransactionMatchListResponse:
    """List suggested, confirmed, auto-confirmed, or rejected transaction matches."""
    return await service.list_matches(
        current_user,
        status=match_status,
        transaction_id=transaction_id,
        statement_id=statement_id,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/review-queue",
    response_model=MatchReviewQueueResponse,
    summary="List uncertain transaction matches awaiting human review",
)
async def get_match_review_queue(
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> MatchReviewQueueResponse:
    """Return suggested matches with side-by-side transaction snapshots for human review."""
    return await service.get_review_queue(current_user, limit=limit, offset=offset)


@router.post(
    "/refunds/match",
    response_model=RefundMatchScanResponse,
    summary="Match refund credits back to original purchase expenses",
)
async def match_refunds(
    payload: RefundMatchRequest,
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
) -> RefundMatchScanResponse:
    """Scan refund transactions and link them to matching original purchase transactions."""
    return await service.match_refunds(current_user, payload)


@router.post(
    "/duplicates/scan",
    response_model=DuplicateScanResponse,
    summary="Detect cross-source duplicate transactions in the ledger",
)
async def detect_cross_source_duplicates(
    payload: DuplicateScanRequest,
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
) -> DuplicateScanResponse:
    """Detect and optionally consolidate duplicates across distinct source channels."""
    return await service.detect_cross_source_duplicates(current_user, payload)


@router.post(
    "/pending/match",
    response_model=PendingToSettledScanResponse,
    summary="Match pending transactions to settled posted entries",
)
async def match_pending_to_settled(
    payload: PendingToSettledScanRequest,
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
) -> PendingToSettledScanResponse:
    """Reconcile pending authorizations or manual entries against posted transactions."""
    return await service.match_pending_to_settled(current_user, payload)


@router.post(
    "/evaluate",
    response_model=CandidateMatchEvaluateResponse,
    summary="Evaluate candidate evidence against existing canonical transactions",
)
async def evaluate_candidate_match(
    payload: CandidateMatchEvaluateRequest,
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
) -> CandidateMatchEvaluateResponse:
    """Score candidate evidence and auto-attach only on strong non-conflicting signals."""
    return await service.evaluate_candidate(current_user, payload)


@router.post(
    "",
    response_model=TransactionMatchResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a suggested transaction match for review",
)
async def create_match(
    payload: TransactionMatchCreate,
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
) -> TransactionMatchResponse:
    """Record a manual suggested reconciliation candidate."""
    return await service.create_match(current_user, payload)


@router.get(
    "/{match_id}",
    response_model=TransactionMatchResponse,
    summary="Get a transaction match by ID",
)
async def get_match(
    match_id: uuid.UUID,
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
) -> TransactionMatchResponse:
    """Retrieve a single transaction match owned by the current user."""
    return await service.get_match(current_user, match_id)


@router.post(
    "/{match_id}/confirm",
    response_model=TransactionMatchResponse,
    summary="Confirm a suggested match and consolidate provenance onto one transaction",
)
async def confirm_match(
    match_id: uuid.UUID,
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
    payload: MatchDecisionRequest | None = None,
) -> TransactionMatchResponse:
    """Confirm a candidate match and attach/merge provenance sources."""
    return await service.confirm_match(
        current_user,
        match_id,
        reason=payload.reason if payload is not None else None,
    )


@router.post(
    "/{match_id}/reject",
    response_model=TransactionMatchResponse,
    summary="Reject a suggested match and keep transactions separate",
)
async def reject_match(
    match_id: uuid.UUID,
    current_user: CurrentUser,
    service: TransactionMatchServiceDep,
    payload: MatchDecisionRequest | None = None,
) -> TransactionMatchResponse:
    """Reject a candidate match so transactions remain independent."""
    return await service.reject_match(
        current_user,
        match_id,
        reason=payload.reason if payload is not None else None,
    )
