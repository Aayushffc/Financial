"""Pydantic schemas for Statement management, duplicate detection, and reconciliation."""

import re
import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.financial_account import AccountType
from app.models.statement import StatementProcessingStatus, StatementType

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class StatementAccountSummary(BaseModel):
    """Lightweight account summary embedded on Statement responses."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    account_type: AccountType
    currency: str


class StatementCreate(BaseModel):
    """Payload to register an uploaded bank or credit card statement."""

    account_id: uuid.UUID
    statement_type: StatementType
    file_name: str = Field(min_length=1, max_length=255)
    file_hash: str = Field(min_length=64, max_length=64)
    storage_location: str | None = Field(default=None, max_length=512)
    statement_period_start: date | None = None
    statement_period_end: date | None = None
    opening_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    closing_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    total_debits: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )
    total_credits: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )
    due_date: date | None = None
    minimum_due: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )
    processing_status: StatementProcessingStatus = StatementProcessingStatus.UPLOADED
    ingestion_job_id: uuid.UUID | None = None

    @field_validator("file_hash")
    @classmethod
    def validate_file_hash(cls, value: str) -> str:
        """Require a 64-character SHA-256 hex digest and normalize to lowercase."""
        cleaned = value.strip().lower()
        if not _SHA256_RE.match(cleaned):
            raise ValueError("file_hash must be a 64-character hex SHA-256 digest")
        return cleaned

    @model_validator(mode="after")
    def validate_period(self) -> "StatementCreate":
        """Ensure statement period end is on or after start when both are supplied."""
        if (
            self.statement_period_start is not None
            and self.statement_period_end is not None
            and self.statement_period_end < self.statement_period_start
        ):
            raise ValueError("statement_period_end must be on or after statement_period_start")
        return self


class StatementUploadRequest(BaseModel):
    """JSON payload carrying base64-encoded statement bytes for hash deduplication."""

    account_id: uuid.UUID
    statement_type: StatementType
    file_name: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1)
    statement_period_start: date | None = None
    statement_period_end: date | None = None
    opening_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    closing_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)


class StatementUpdate(BaseModel):
    """Partial update payload for Statement metadata, balances, and status."""

    storage_location: str | None = Field(default=None, max_length=512)
    statement_period_start: date | None = None
    statement_period_end: date | None = None
    opening_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    closing_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    total_debits: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )
    total_credits: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )
    due_date: date | None = None
    minimum_due: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )
    processing_status: StatementProcessingStatus | None = None
    ingestion_job_id: uuid.UUID | None = None


class StatementResponse(BaseModel):
    """Serialized Statement document metadata."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    account_id: uuid.UUID
    statement_type: StatementType
    file_name: str
    file_hash: str
    storage_location: str | None = None
    statement_period_start: date | None = None
    statement_period_end: date | None = None
    opening_balance: Decimal | None = None
    closing_balance: Decimal | None = None
    total_debits: Decimal | None = None
    total_credits: Decimal | None = None
    due_date: date | None = None
    minimum_due: Decimal | None = None
    processing_status: StatementProcessingStatus
    ingestion_job_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    account: StatementAccountSummary | None = None


class StatementCreateResponse(BaseModel):
    """Response returned when uploading or registering a Statement."""

    statement: StatementResponse
    duplicate_detected: bool


class StatementListResponse(BaseModel):
    """Paginated list of Statement records."""

    items: list[StatementResponse]
    total: int
    limit: int
    offset: int


class StatementReconciliationResponse(BaseModel):
    """Balance check comparing statement totals against canonical ledger transactions."""

    statement_id: uuid.UUID
    statement_type: StatementType
    opening_balance: Decimal | None = None
    closing_balance: Decimal | None = None
    statement_debits: Decimal | None = None
    statement_credits: Decimal | None = None
    expected_closing_from_statement_totals: Decimal | None = None
    statement_internal_discrepancy: Decimal | None = None
    ledger_debits: Decimal
    ledger_credits: Decimal
    ledger_transaction_count: int
    ledger_computed_closing: Decimal | None = None
    ledger_vs_closing_discrepancy: Decimal | None = None
    is_balanced: bool
    source_scope: str


class StatementFromAttachmentRequest(BaseModel):
    """Parse a synced Gmail PDF attachment in memory into a registered Statement + RAG doc."""

    account_id: uuid.UUID
    password: str | None = None
    auto_index_rag: bool = True
    use_llm: bool = True


class StatementFromAttachmentResponse(BaseModel):
    """Outcome of parsing and registering a Gmail statement attachment."""

    statement: StatementResponse
    duplicate_detected: bool
    parsed_by: str
    rag_document_id: uuid.UUID | None = None
    embedded_chunks: int = 0
