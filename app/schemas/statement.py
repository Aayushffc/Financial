"""Pydantic schemas for Statement management, duplicate detection, and reconciliation."""

import re
import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.financial_account import AccountType
from app.models.ingestion_job import IngestionJobStatus
from app.models.statement import StatementProcessingStatus, StatementType
from app.models.transaction import PaymentMethod, TransactionDirection, TransactionKind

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


class StatementPreviewAttachmentRequest(BaseModel):
    """Optional overrides/password to preview a synced Gmail PDF/CSV statement attachment."""

    account_id: uuid.UUID | None = None
    password: str | None = None
    use_llm: bool = True


class StatementFromAttachmentResponse(BaseModel):
    """Outcome of parsing and registering a Gmail statement attachment."""

    statement: StatementResponse
    duplicate_detected: bool
    parsed_by: str
    rag_document_id: uuid.UUID | None = None
    embedded_chunks: int = 0


class StatementDetectedAccount(BaseModel):
    """Detected or matched account metadata extracted from a statement file."""

    matched_account_id: uuid.UUID | None = None
    matched_account_name: str | None = None
    action: str  # "use_existing" | "create_new"
    suggested_name: str
    account_type: AccountType
    institution: str | None = None
    masked_number: str | None = None
    last_four_digits: str | None = None
    currency: str = "INR"
    credit_limit: Decimal | None = None
    current_balance: Decimal | None = None


class StatementValidationSummary(BaseModel):
    """Mathematical balance, running-continuity, and duplicate validation report."""

    status: str  # "balanced" | "discrepancy" | "unverified"
    opening_balance: Decimal | None = None
    closing_balance: Decimal | None = None
    computed_closing_balance: Decimal | None = None
    discrepancy: Decimal | None = None
    total_debits: Decimal
    total_credits: Decimal
    line_count: int
    running_balance_mismatches: int = 0
    already_imported_lines: int = 0
    matched_gmail_lines: int = 0
    new_lines: int = 0
    warnings: list[str] = Field(default_factory=list)


class StatementPreviewLine(BaseModel):
    """Parsed, normalized, and pre-matched statement transaction row for review."""

    row_index: int
    occurred_at: date
    description: str
    cleaned_description: str
    merchant_name: str | None = None
    amount: Decimal
    currency: str = "INR"
    direction: TransactionDirection
    kind: TransactionKind
    payment_method: PaymentMethod
    category: str | None = None
    subcategory: str | None = None
    reference_number: str | None = None
    balance: Decimal | None = None
    external_ref: str
    reconcile_status: str  # "new" | "matched_email" | "already_imported"
    matched_transaction_id: uuid.UUID | None = None
    matched_transaction_merchant: str | None = None
    matched_transaction_description: str | None = None
    include: bool = True


class StatementImportPreviewRequest(BaseModel):
    """Upload base64 CSV or PDF statement bytes to parse, detect account, and preview import."""

    file_name: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1)
    account_id: uuid.UUID | None = None
    password: str | None = None
    use_llm: bool = True


class StatementImportPreviewResponse(BaseModel):
    """Dry-run statement import analysis before committing to the canonical ledger."""

    status: str  # "ready" | "password_required" | "duplicate_file"
    is_password_protected: bool = False
    invalid_password: bool = False
    error_message: str | None = None
    file_name: str
    file_format: str
    file_hash: str
    parsed_by: str
    page_count: int | None = None
    duplicate_statement_id: uuid.UUID | None = None
    email_attachment_id: uuid.UUID | None = None
    statement_type: StatementType
    statement_period_start: date | None = None
    statement_period_end: date | None = None
    due_date: date | None = None
    minimum_due: Decimal | None = None
    detected_account: StatementDetectedAccount | None = None
    validation: StatementValidationSummary | None = None
    lines: list[StatementPreviewLine] = Field(default_factory=list)


class StatementImportCommitLine(BaseModel):
    """User-confirmed statement line payload written during commit."""

    row_index: int
    occurred_at: date
    description: str
    cleaned_description: str | None = None
    merchant_name: str | None = None
    amount: Decimal = Field(gt=Decimal("0"), max_digits=14, decimal_places=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    direction: TransactionDirection
    kind: TransactionKind = TransactionKind.EXPENSE
    payment_method: PaymentMethod = PaymentMethod.BANK_TRANSFER
    category: str | None = None
    subcategory: str | None = None
    reference_number: str | None = None
    external_ref: str = Field(min_length=1, max_length=255)
    matched_transaction_id: uuid.UUID | None = None
    include: bool = True


class StatementImportCommitRequest(BaseModel):
    """Confirm statement metadata, target/auto-created account, and lines to import."""

    file_name: str = Field(min_length=1, max_length=255)
    content_base64: str | None = None
    file_hash: str | None = None
    email_attachment_id: uuid.UUID | None = None
    account_id: uuid.UUID | None = None
    create_account: bool = False
    account_name: str | None = Field(default=None, max_length=120)
    account_type: AccountType = AccountType.BANK
    institution: str | None = Field(default=None, max_length=120)
    masked_number: str | None = Field(default=None, max_length=16)
    last_four_digits: str | None = Field(default=None, max_length=4)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    credit_limit: Decimal | None = Field(
        default=None, gt=Decimal("0"), max_digits=14, decimal_places=2
    )
    statement_type: StatementType = StatementType.BANK
    statement_period_start: date | None = None
    statement_period_end: date | None = None
    opening_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    closing_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    total_debits: Decimal | None = Field(
        default=None, ge=Decimal("0"), max_digits=14, decimal_places=2
    )
    total_credits: Decimal | None = Field(
        default=None, ge=Decimal("0"), max_digits=14, decimal_places=2
    )
    due_date: date | None = None
    minimum_due: Decimal | None = Field(
        default=None, ge=Decimal("0"), max_digits=14, decimal_places=2
    )
    update_account_balance: bool = True
    index_rag: bool = True
    password: str | None = None
    lines: list[StatementImportCommitLine] = Field(default_factory=list)


class StatementImportCommitResponse(BaseModel):
    """Outcome of committing a parsed bank/card statement to the ledger."""

    statement: StatementResponse
    account_id: uuid.UUID
    account_created: bool
    account_updated: bool
    created_transactions: int
    matched_email_transactions: int
    skipped_already_imported: int
    removed_assistant_transactions: int = 0
    rag_document_id: uuid.UUID | None = None
    embedded_chunks: int = 0


class StatementImportJobQueuedResponse(BaseModel):
    """Acknowledgement returned when queuing statement parse or commit to the background worker."""

    job_id: uuid.UUID
    status: IngestionJobStatus
    action: str  # "preview" | "commit"
    created_at: datetime


class StatementImportJobStatusResponse(BaseModel):
    """Live worker job status and completed preview or commit result."""

    job_id: uuid.UUID
    status: IngestionJobStatus
    action: str | None = None
    messages_discovered: int = 0
    messages_processed: int = 0
    messages_skipped: int = 0
    error_code: str | None = None
    error_message: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    preview_result: StatementImportPreviewResponse | None = None
    commit_result: StatementImportCommitResponse | None = None
