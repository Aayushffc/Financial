"""API endpoints for Statement upload, deduplication, listing, and reconciliation."""

import base64
import binascii
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.core.exceptions import DomainValidationError
from app.models.statement import StatementProcessingStatus, StatementType
from app.schemas.statement import (
    StatementCreate,
    StatementCreateResponse,
    StatementFromAttachmentRequest,
    StatementFromAttachmentResponse,
    StatementImportCommitRequest,
    StatementImportCommitResponse,
    StatementImportJobQueuedResponse,
    StatementImportJobStatusResponse,
    StatementImportPreviewRequest,
    StatementImportPreviewResponse,
    StatementListResponse,
    StatementPreviewAttachmentRequest,
    StatementReconciliationResponse,
    StatementResponse,
    StatementUpdate,
    StatementUploadRequest,
)
from app.schemas.transaction_match import (
    StatementReconcileLinesRequest,
    StatementReconcileLinesResponse,
)
from app.services.statement_import_service import StatementImportService
from app.services.statement_service import StatementService
from app.services.transaction_match_service import TransactionMatchService

router = APIRouter()


def get_statement_service(session: DbSession) -> StatementService:
    """Provide a StatementService bound to the active request DB session."""
    return StatementService(session)


def get_match_service_for_statement(session: DbSession) -> TransactionMatchService:
    """Provide a TransactionMatchService bound to the active request DB session."""
    return TransactionMatchService(session)


def get_statement_import_service(session: DbSession) -> StatementImportService:
    """Provide a StatementImportService bound to the active request DB session."""
    return StatementImportService(session)


StatementServiceDep = Annotated[StatementService, Depends(get_statement_service)]
StatementImportServiceDep = Annotated[
    StatementImportService,
    Depends(get_statement_import_service),
]
StatementMatchServiceDep = Annotated[
    TransactionMatchService,
    Depends(get_match_service_for_statement),
]


@router.get(
    "",
    response_model=StatementListResponse,
    summary="List uploaded bank and credit card statements",
)
async def list_statements(
    current_user: CurrentUser,
    service: StatementServiceDep,
    account_id: Annotated[uuid.UUID | None, Query()] = None,
    statement_type: Annotated[StatementType | None, Query()] = None,
    processing_status: Annotated[StatementProcessingStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> StatementListResponse:
    """Return paginated statements owned by the authenticated user."""
    return await service.list_statements(
        current_user,
        account_id=account_id,
        statement_type=statement_type,
        processing_status=processing_status,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=StatementCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a statement by SHA-256 file_hash with duplicate detection",
)
async def create_statement(
    payload: StatementCreate,
    current_user: CurrentUser,
    service: StatementServiceDep,
) -> StatementCreateResponse:
    """Register a statement document; flags duplicate uploads sharing ``file_hash``."""
    return await service.register_statement(current_user, payload)


@router.post(
    "/upload",
    response_model=StatementCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload base64-encoded statement bytes with SHA-256 duplicate detection",
)
async def upload_statement(
    payload: StatementUploadRequest,
    current_user: CurrentUser,
    service: StatementServiceDep,
) -> StatementCreateResponse:
    """Decode uploaded statement bytes, hash them, and register or detect duplicate."""
    try:
        raw_bytes = base64.b64decode(payload.content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DomainValidationError("content_base64 must be valid base64 data") from exc
    return await service.upload_statement(
        current_user,
        account_id=payload.account_id,
        statement_type=payload.statement_type,
        file_name=payload.file_name,
        file_bytes=raw_bytes,
        statement_period_start=payload.statement_period_start,
        statement_period_end=payload.statement_period_end,
        opening_balance=payload.opening_balance,
        closing_balance=payload.closing_balance,
    )


@router.post(
    "/from-email-attachment/{attachment_id}",
    response_model=StatementFromAttachmentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Parse synced Gmail PDF attachment and register Statement",
)
async def import_statement_from_email_attachment(
    attachment_id: uuid.UUID,
    payload: StatementFromAttachmentRequest,
    current_user: CurrentUser,
    service: StatementServiceDep,
) -> StatementFromAttachmentResponse:
    """Parse a synced email PDF statement in memory and index into Statements + RAG."""
    return await service.import_from_email_attachment(current_user, attachment_id, payload)


@router.post(
    "/import/preview",
    response_model=StatementImportPreviewResponse,
    summary=(
        "Preview without writing; review the account match, transactions, and balance checks"
    ),
)
async def preview_statement_import(
    payload: StatementImportPreviewRequest,
    current_user: CurrentUser,
    service: StatementImportServiceDep,
) -> StatementImportPreviewResponse:
    """Parse uploaded CSV/PDF bytes (handling PDF passwords), detect account, and preview rows."""
    return await service.preview_import(current_user, payload)


@router.post(
    "/import/preview-attachment/{attachment_id}",
    response_model=StatementImportPreviewResponse,
    summary="Download a synced Gmail PDF/CSV statement attachment and preview full ledger import",
)
async def preview_gmail_attachment_import(
    attachment_id: uuid.UUID,
    payload: StatementPreviewAttachmentRequest,
    current_user: CurrentUser,
    service: StatementImportServiceDep,
) -> StatementImportPreviewResponse:
    """Download a Gmail statement attachment in memory and preview line-level import."""
    return await service.preview_from_email_attachment(
        current_user,
        attachment_id,
        account_id=payload.account_id,
        password=payload.password,
        use_llm=payload.use_llm,
    )


@router.post(
    "/import/commit",
    response_model=StatementImportCommitResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Commit the reviewed statement import to accounts, statements, and transactions",
)
async def commit_statement_import(
    payload: StatementImportCommitRequest,
    current_user: CurrentUser,
    service: StatementImportServiceDep,
) -> StatementImportCommitResponse:
    """Create or update the matched account and commit statement-first transactions."""
    return await service.commit_import(current_user, payload)


@router.post(
    "/import/preview-job",
    response_model=StatementImportJobQueuedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue statement preview parsing and validation on the background worker",
)
async def queue_statement_preview_job(
    payload: StatementImportPreviewRequest,
    current_user: CurrentUser,
    service: StatementImportServiceDep,
) -> StatementImportJobQueuedResponse:
    """Queue CSV/PDF parsing + normalization to run in ``uv run finance worker``."""
    return await service.queue_preview_job(current_user, payload)


@router.post(
    "/import/preview-attachment-job/{attachment_id}",
    response_model=StatementImportJobQueuedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue synced Gmail PDF statement preview on the background worker",
)
async def queue_attachment_preview_job(
    attachment_id: uuid.UUID,
    payload: StatementPreviewAttachmentRequest,
    current_user: CurrentUser,
    service: StatementImportServiceDep,
) -> StatementImportJobQueuedResponse:
    """Queue Gmail attachment statement parsing to run in ``uv run finance worker``."""
    return await service.queue_attachment_preview_job(current_user, attachment_id, payload)


@router.post(
    "/import/commit-job",
    response_model=StatementImportJobQueuedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue the reviewed statement import and RAG indexing on the background worker",
)
async def queue_statement_commit_job(
    payload: StatementImportCommitRequest,
    current_user: CurrentUser,
    service: StatementImportServiceDep,
) -> StatementImportJobQueuedResponse:
    """Queue ledger commit + RAG embedding to run in ``uv run finance worker``."""
    return await service.queue_commit_job(current_user, payload)


@router.get(
    "/import/jobs/{job_id}",
    response_model=StatementImportJobStatusResponse,
    summary="Poll background statement import job status and result",
)
async def get_statement_import_job(
    job_id: uuid.UUID,
    current_user: CurrentUser,
    service: StatementImportServiceDep,
) -> StatementImportJobStatusResponse:
    """Poll worker status and retrieve parsed preview or commit summary once completed."""
    return await service.get_import_job_status(current_user, job_id)


@router.get(
    "/{statement_id}",
    response_model=StatementResponse,
    summary="Get a statement by ID",
)
async def get_statement(
    statement_id: uuid.UUID,
    current_user: CurrentUser,
    service: StatementServiceDep,
) -> StatementResponse:
    """Retrieve a single statement owned by the current user."""
    return await service.get_statement(current_user, statement_id)


@router.patch(
    "/{statement_id}",
    response_model=StatementResponse,
    summary="Update statement balances, dates, or processing status",
)
async def update_statement(
    statement_id: uuid.UUID,
    payload: StatementUpdate,
    current_user: CurrentUser,
    service: StatementServiceDep,
) -> StatementResponse:
    """Update extracted statement metadata or processing lifecycle status."""
    return await service.update_statement(current_user, statement_id, payload)


@router.get(
    "/{statement_id}/reconcile",
    response_model=StatementReconciliationResponse,
    summary="Reconcile statement opening/closing balances against ledger transactions",
)
async def reconcile_statement(
    statement_id: uuid.UUID,
    current_user: CurrentUser,
    service: StatementServiceDep,
) -> StatementReconciliationResponse:
    """Verify extracted ledger transactions against statement opening and closing balances."""
    return await service.reconcile_statement(current_user, statement_id)


@router.post(
    "/{statement_id}/reconcile-lines",
    response_model=StatementReconcileLinesResponse,
    summary="Reconcile extracted statement lines against canonical ledger transactions",
)
async def reconcile_statement_lines(
    statement_id: uuid.UUID,
    payload: StatementReconcileLinesRequest,
    current_user: CurrentUser,
    service: StatementMatchServiceDep,
) -> StatementReconcileLinesResponse:
    """Match extracted statement lines to ledger transactions and verify balances."""
    return await service.reconcile_statement_lines(current_user, statement_id, payload)
