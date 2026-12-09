"""API endpoints for Gmail sync jobs, raw financial records, and attachment inspection."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.models.ingestion_job import IngestionJobStatus
from app.models.raw_financial_record import EmailClassification, RecordProcessingStatus
from app.schemas.ingestion import (
    AttachmentInspectionResponse,
    EmailSyncStateResponse,
    GmailBackfillRequest,
    GmailSyncRequest,
    GmailSyncSummaryResponse,
    IngestionJobListResponse,
    IngestionJobResponse,
    RawFinancialRecordResponse,
    RawRecordListResponse,
    RecordIgnoreBatchRequest,
    RecordIgnoreBatchResponse,
    RecordStageRunRequest,
    RecordStageRunResponse,
    RetryJobRequest,
    SmartProcessRequest,
    SmartProcessResponse,
)
from app.services.ingestion import (
    EmailClassificationService,
    EmailSyncService,
    TransactionExtractionService,
)

router = APIRouter()


def get_email_sync_service(session: DbSession) -> EmailSyncService:
    """Provide an EmailSyncService bound to the active request DB session."""
    return EmailSyncService(session)


def get_email_classification_service(session: DbSession) -> EmailClassificationService:
    """Provide an EmailClassificationService bound to the active request DB session."""
    return EmailClassificationService(session)


def get_transaction_extraction_service(session: DbSession) -> TransactionExtractionService:
    """Provide a TransactionExtractionService bound to the active request DB session."""
    return TransactionExtractionService(session)


EmailSyncServiceDep = Annotated[EmailSyncService, Depends(get_email_sync_service)]
ClassificationServiceDep = Annotated[
    EmailClassificationService,
    Depends(get_email_classification_service),
]
ExtractionServiceDep = Annotated[
    TransactionExtractionService,
    Depends(get_transaction_extraction_service),
]


@router.post(
    "/gmail/sync",
    response_model=GmailSyncSummaryResponse,
    summary="Sync messages from a connected Gmail account",
)
async def sync_gmail(
    payload: GmailSyncRequest,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
) -> GmailSyncSummaryResponse:
    """Execute a Gmail sync job, store raw records & attachments, and optionally process."""
    result = await service.sync_gmail_messages(
        current_user,
        connection_id=payload.connection_id,
        query=payload.query,
        lookback_days=payload.lookback_days,
        use_default_query=payload.use_default_query,
        max_messages=payload.max_messages,
        full_sync=payload.full_sync,
        auto_process=payload.auto_process,
        use_llm_fallback=payload.use_llm_fallback,
    )
    return GmailSyncSummaryResponse(
        job_id=result.job_id,
        job_status=result.job_status,
        job_type=result.job_type,
        connection_id=result.connection_id,
        sync_mode=result.sync_mode,
        search_query=result.search_query,
        fetched_count=result.fetched_count,
        skipped_existing_count=result.skipped_existing_count,
        classified_count=result.classified_count,
        extracted_count=result.extracted_count,
        ignored_count=result.ignored_count,
        failed_count=result.failed_count,
        sync_cursor=result.sync_cursor,
        records=[RawFinancialRecordResponse.model_validate(row) for row in result.records],
    )


@router.post(
    "/gmail/sync/jobs",
    response_model=IngestionJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue a full Gmail backfill",
)
async def enqueue_gmail_backfill(
    payload: GmailBackfillRequest,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
) -> IngestionJobResponse:
    """Queue an unbounded Gmail history sync for the PostgreSQL-backed worker."""
    job = await service.enqueue_gmail_backfill(
        current_user,
        connection_id=payload.connection_id,
        query=payload.query,
        lookback_days=payload.lookback_days,
        use_default_query=payload.use_default_query,
        auto_process=payload.auto_process,
        use_llm_fallback=payload.use_llm_fallback,
    )
    return IngestionJobResponse.model_validate(job)


@router.get(
    "/sync-state/{connection_id}",
    response_model=EmailSyncStateResponse,
    summary="Get Gmail connection sync state and latest job status",
)
async def get_sync_state(
    connection_id: uuid.UUID,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
) -> EmailSyncStateResponse:
    """Retrieve 1:1 EmailSync state with derived latest IngestionJob status."""
    state, latest_job = await service.get_sync_state(current_user, connection_id)
    return EmailSyncStateResponse(
        id=state.id,
        connection_id=state.connection_id,
        last_history_id=state.last_history_id,
        sync_query=state.sync_query,
        initial_sync_lookback_days=state.initial_sync_lookback_days,
        initial_sync_completed_at=state.initial_sync_completed_at,
        last_synced_at=state.last_synced_at,
        latest_job_id=latest_job.id if latest_job else None,
        latest_job_status=latest_job.status if latest_job else None,
        latest_checkpoint_page_token=latest_job.page_token_checkpoint if latest_job else None,
        created_at=state.created_at,
        updated_at=state.updated_at,
    )


@router.get(
    "/jobs",
    response_model=IngestionJobListResponse,
    summary="List ingestion jobs",
)
async def list_ingestion_jobs(
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
    connection_id: uuid.UUID | None = None,
    status: IngestionJobStatus | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> IngestionJobListResponse:
    """List Gmail ingestion jobs with status and connection filtering."""
    items, total = await service.list_jobs(
        current_user,
        connection_id=connection_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return IngestionJobListResponse(
        items=[IngestionJobResponse.model_validate(row) for row in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/jobs/{job_id}",
    response_model=IngestionJobResponse,
    summary="Get ingestion job detail",
)
async def get_ingestion_job(
    job_id: uuid.UUID,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
) -> IngestionJobResponse:
    """Retrieve lifecycle status, counters, and checkpoint details for one job."""
    job = await service.get_job(current_user, job_id)
    return IngestionJobResponse.model_validate(job)


@router.post(
    "/jobs/{job_id}/retry",
    response_model=GmailSyncSummaryResponse,
    summary="Retry or resume a failed/partial ingestion job",
)
async def retry_ingestion_job(
    job_id: uuid.UUID,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
    payload: RetryJobRequest | None = None,
) -> GmailSyncSummaryResponse:
    """Resume a failed or interrupted ingestion job from its saved checkpoint."""
    req = payload or RetryJobRequest()
    result = await service.retry_ingestion_job(
        current_user,
        job_id,
        max_messages=req.max_messages,
        auto_process=req.auto_process,
        use_llm_fallback=req.use_llm_fallback,
    )
    return GmailSyncSummaryResponse(
        job_id=result.job_id,
        job_status=result.job_status,
        job_type=result.job_type,
        connection_id=result.connection_id,
        sync_mode=result.sync_mode,
        search_query=result.search_query,
        fetched_count=result.fetched_count,
        skipped_existing_count=result.skipped_existing_count,
        classified_count=result.classified_count,
        extracted_count=result.extracted_count,
        ignored_count=result.ignored_count,
        failed_count=result.failed_count,
        sync_cursor=result.sync_cursor,
        records=[RawFinancialRecordResponse.model_validate(row) for row in result.records],
    )


@router.post(
    "/records/classify",
    response_model=RecordStageRunResponse,
    summary="Classify pending fetched raw records",
)
async def classify_pending_records(
    payload: RecordStageRunRequest,
    current_user: CurrentUser,
    service: ClassificationServiceDep,
) -> RecordStageRunResponse:
    """Classify all ``fetched`` raw financial records for the active user."""
    items = await service.classify_pending_records(
        current_user.id,
        connection_id=payload.connection_id,
        limit=payload.limit,
    )
    return RecordStageRunResponse(
        processed_count=len(items),
        items=[RawFinancialRecordResponse.model_validate(row) for row in items],
    )


@router.post(
    "/records/extract",
    response_model=RecordStageRunResponse,
    summary="Extract transaction candidates from classified raw records",
)
async def extract_pending_records(
    payload: RecordStageRunRequest,
    current_user: CurrentUser,
    service: ExtractionServiceDep,
) -> RecordStageRunResponse:
    """Extract structured transaction candidates from ``classified`` records."""
    items = await service.extract_pending_records(
        current_user.id,
        connection_id=payload.connection_id,
        limit=payload.limit,
        use_llm_fallback=payload.use_llm_fallback,
    )
    return RecordStageRunResponse(
        processed_count=len(items),
        items=[RawFinancialRecordResponse.model_validate(row) for row in items],
    )


@router.post(
    "/records/retry-failed",
    response_model=RecordStageRunResponse,
    summary="Retry extraction on failed raw records",
)
async def retry_failed_records(
    payload: RecordStageRunRequest,
    current_user: CurrentUser,
    service: ExtractionServiceDep,
) -> RecordStageRunResponse:
    """Re-run extraction on previously failed raw records."""
    items = await service.retry_failed_records(
        current_user.id,
        connection_id=payload.connection_id,
        limit=payload.limit,
        use_llm_fallback=payload.use_llm_fallback,
    )
    return RecordStageRunResponse(
        processed_count=len(items),
        items=[RawFinancialRecordResponse.model_validate(row) for row in items],
    )


@router.get(
    "/records",
    response_model=RawRecordListResponse,
    summary="List persisted raw financial records",
)
async def list_raw_records(
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
    connection_id: uuid.UUID | None = None,
    ingestion_job_id: uuid.UUID | None = None,
    classification: EmailClassification | None = None,
    processing_status: RecordProcessingStatus | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> RawRecordListResponse:
    """List durable raw financial records with filtering and pagination."""
    items, total = await service.list_records(
        current_user,
        connection_id=connection_id,
        ingestion_job_id=ingestion_job_id,
        classification=classification,
        processing_status=processing_status,
        limit=limit,
        offset=offset,
    )
    return RawRecordListResponse(
        items=[RawFinancialRecordResponse.model_validate(row) for row in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/records/smart-process",
    response_model=SmartProcessResponse,
    summary="Classify pending emails and run AI/deterministic extraction + junk filtering",
)
async def smart_process_records(
    payload: SmartProcessRequest,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
) -> SmartProcessResponse:
    """Run classification and extraction across pending emails in one step."""
    (
        classified_count,
        extracted_count,
        ignored_count,
        failed_count,
        items,
    ) = await service.smart_process_records(
        current_user,
        connection_id=payload.connection_id,
        limit=payload.limit,
        use_llm_fallback=payload.use_llm_fallback,
    )
    return SmartProcessResponse(
        classified_count=classified_count,
        extracted_count=extracted_count,
        ignored_count=ignored_count,
        failed_count=failed_count,
        items=[RawFinancialRecordResponse.model_validate(row) for row in items],
    )


@router.post(
    "/records/ignore-batch",
    response_model=RecordIgnoreBatchResponse,
    summary="Mark multiple raw email records as ignored",
)
async def ignore_records_batch(
    payload: RecordIgnoreBatchRequest,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
) -> RecordIgnoreBatchResponse:
    """Bulk-ignore junk or promotional raw emails so they leave the review queue."""
    ignored_count = await service.ignore_records_batch(current_user, payload.record_ids)
    return RecordIgnoreBatchResponse(ignored_count=ignored_count)


@router.post(
    "/records/{record_id}/ignore",
    response_model=RawFinancialRecordResponse,
    summary="Mark one raw email record as ignored",
)
async def ignore_raw_record(
    record_id: uuid.UUID,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
) -> RawFinancialRecordResponse:
    """Mark one junk or non-applicable raw email as ignored."""
    row = await service.ignore_record(current_user, record_id)
    return RawFinancialRecordResponse.model_validate(row)


@router.get(
    "/records/{record_id}",
    response_model=RawFinancialRecordResponse,
    summary="Get raw financial record detail",
)
async def get_raw_record(
    record_id: uuid.UUID,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
) -> RawFinancialRecordResponse:
    """Retrieve raw content, classification, extracted payload, and attachment metadata."""
    row = await service.get_record(current_user, record_id)
    return RawFinancialRecordResponse.model_validate(row)


@router.post(
    "/records/{record_id}/attachments/{attachment_id}/inspect",
    response_model=AttachmentInspectionResponse,
    summary="Download and verify a Gmail attachment in memory",
)
async def inspect_record_attachment(
    record_id: uuid.UUID,
    attachment_id: str,
    current_user: CurrentUser,
    service: EmailSyncServiceDep,
) -> AttachmentInspectionResponse:
    """Download an attachment from Gmail, compute SHA-256, and update attachment metadata."""
    result = await service.inspect_record_attachment(
        current_user,
        record_id=record_id,
        attachment_id=attachment_id,
    )
    return AttachmentInspectionResponse(
        filename=result.filename,
        mime_type=result.mime_type,
        declared_size=result.declared_size,
        byte_length=result.byte_length,
        content_hash=result.content_hash,
        detected_format=result.detected_format,
        parser_readable=result.parser_readable,
        is_password_protected=result.is_password_protected,
        password_hint=result.password_hint,
        summary_details=result.summary_details,
    )
