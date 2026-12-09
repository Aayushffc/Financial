"""Pydantic schemas for Gmail sync state, ingestion jobs, raw records, and attachments."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.email_attachment import AttachmentProcessingStatus
from app.models.ingestion_job import IngestionJobStatus, IngestionJobType
from app.models.raw_financial_record import (
    EmailClassification,
    RawSourceType,
    RecordProcessingStatus,
)


class GmailSyncRequest(BaseModel):
    """Parameters for triggering a Gmail synchronization job."""

    connection_id: uuid.UUID
    query: str | None = Field(
        default=None,
        description="Optional Gmail search query (overrides default financial query when set)",
    )
    lookback_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="Optional initial lookback window in days (default: 365)",
    )
    use_default_query: bool = Field(
        default=True,
        description="Apply default financial search query when no custom query is provided",
    )
    max_messages: int = Field(default=50, ge=1, le=500)
    full_sync: bool = Field(
        default=False,
        description="Ignore stored historyId cursor and list messages directly",
    )
    auto_process: bool = Field(
        default=True,
        description="Automatically classify fetched records and extract transaction candidates",
    )
    use_llm_fallback: bool = Field(
        default=False,
        description="Use Groq LLM extraction when deterministic regex rules miss key fields",
    )


class GmailBackfillRequest(BaseModel):
    """Parameters for queuing a full Gmail backfill handled by the worker."""

    connection_id: uuid.UUID
    query: str | None = Field(
        default=None,
        description="Optional Gmail search query; overrides the default financial query",
    )
    lookback_days: int = Field(default=365, ge=1, le=3650)
    use_default_query: bool = True
    auto_process: bool = True
    use_llm_fallback: bool = False


class RecordStageRunRequest(BaseModel):
    """Parameters for running classification, extraction, or retry on raw records."""

    connection_id: uuid.UUID | None = None
    limit: int = Field(default=100, ge=1, le=500)
    use_llm_fallback: bool = False


class RetryJobRequest(BaseModel):
    """Optional overrides when retrying a failed or partial ingestion job."""

    max_messages: int = Field(default=50, ge=1, le=500)
    auto_process: bool = True
    use_llm_fallback: bool = False


class EmailAttachmentResponse(BaseModel):
    """Metadata representation of an EmailAttachment (without binary bytes)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    raw_financial_record_id: uuid.UUID
    gmail_attachment_id: str | None = None
    filename: str
    mime_type: str
    file_size: int
    content_hash: str | None = None
    storage_location: str | None = None
    is_password_protected: bool
    password_hint: str | None = None
    processing_status: AttachmentProcessingStatus
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class RawFinancialRecordResponse(BaseModel):
    """Serialized representation of a durable RawFinancialRecord and its attachments."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    connection_id: uuid.UUID | None = None
    ingestion_job_id: uuid.UUID | None = None
    source_type: RawSourceType
    source_record_id: str
    gmail_message_id: str | None = None
    gmail_thread_id: str | None = None
    history_id: str | None = None
    sender: str
    sender_email: str | None = None
    subject: str
    received_at: datetime
    snippet: str | None = None
    raw_content: str | None = None
    content_hash: str
    is_redacted: bool
    retained_until: datetime | None = None
    classification: EmailClassification
    classification_confidence: Decimal | None = None
    classification_reason: str | None = None
    processing_status: RecordProcessingStatus
    extracted_payload: dict[str, Any] | None = None
    retry_count: int
    error_message: str | None = None
    attachments: list[EmailAttachmentResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class RawRecordListResponse(BaseModel):
    """Paginated list of raw financial records."""

    items: list[RawFinancialRecordResponse]
    total: int
    limit: int
    offset: int


class EmailSyncStateResponse(BaseModel):
    """Per-connection permanent Gmail sync state with derived latest job status."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    connection_id: uuid.UUID
    last_history_id: str | None = None
    sync_query: str | None = None
    initial_sync_lookback_days: int
    initial_sync_completed_at: datetime | None = None
    last_synced_at: datetime | None = None
    latest_job_id: uuid.UUID | None = None
    latest_job_status: IngestionJobStatus | None = None
    latest_checkpoint_page_token: str | None = None
    created_at: datetime
    updated_at: datetime


class IngestionJobResponse(BaseModel):
    """Audit status and metrics of an ingestion job."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    connection_id: uuid.UUID | None = None
    email_sync_id: uuid.UUID | None = None
    job_type: IngestionJobType
    status: IngestionJobStatus
    search_query: str | None = None
    cursor_before: str | None = None
    cursor_after: str | None = None
    page_token_checkpoint: str | None = None
    use_default_query: bool
    auto_process: bool
    use_llm_fallback: bool
    messages_discovered: int
    messages_processed: int
    messages_skipped: int
    messages_failed: int
    retry_count: int
    max_retries: int
    next_retry_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None
    error_details: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime


class IngestionJobListResponse(BaseModel):
    """Paginated list of ingestion jobs."""

    items: list[IngestionJobResponse]
    total: int
    limit: int
    offset: int


class GmailSyncSummaryResponse(BaseModel):
    """Summary returned after a Gmail synchronization job."""

    job_id: uuid.UUID
    job_status: IngestionJobStatus
    job_type: IngestionJobType
    connection_id: uuid.UUID
    sync_mode: str
    search_query: str | None = None
    fetched_count: int
    skipped_existing_count: int
    classified_count: int
    extracted_count: int
    ignored_count: int
    failed_count: int
    sync_cursor: str | None = None
    records: list[RawFinancialRecordResponse]


class RecordStageRunResponse(BaseModel):
    """Summary returned after classifying, extracting, or retrying raw records."""

    processed_count: int
    items: list[RawFinancialRecordResponse]


class AttachmentInspectionResponse(BaseModel):
    """Metadata, content hash, and parser readiness check for a Gmail attachment."""

    filename: str
    mime_type: str
    declared_size: int
    byte_length: int
    content_hash: str
    detected_format: str
    parser_readable: bool
    is_password_protected: bool
    password_hint: str | None = None
    summary_details: dict[str, Any]


class RecordIgnoreBatchRequest(BaseModel):
    """Mark multiple raw email records as ignored junk."""

    record_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)


class RecordIgnoreBatchResponse(BaseModel):
    """Summary of raw email records marked ignored."""

    ignored_count: int


class SmartProcessRequest(BaseModel):
    """Run deterministic classification plus AI/rule extraction across pending raw emails."""

    connection_id: uuid.UUID | None = None
    limit: int = Field(default=100, ge=1, le=500)
    use_llm_fallback: bool = True


class SmartProcessResponse(BaseModel):
    """Combined counts from classification, AI junk filtering, and extraction."""

    classified_count: int
    extracted_count: int
    ignored_count: int
    failed_count: int
    items: list[RawFinancialRecordResponse] = Field(default_factory=list)
