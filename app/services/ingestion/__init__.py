"""Gmail ingestion pipeline services."""

from app.services.ingestion.attachment_inspector import (
    AttachmentInspectionResult,
    compute_sha256,
    extract_password_hint,
    inspect_attachment_bytes,
)
from app.services.ingestion.email_classification_service import (
    ClassificationResult,
    EmailClassificationService,
    classify_email_content,
)
from app.services.ingestion.email_sync_service import (
    EmailSyncService,
    GmailSyncResult,
    build_default_financial_query,
    compute_record_content_hash,
    filter_safe_headers,
    redact_sensitive_content,
)
from app.services.ingestion.transaction_extraction_service import (
    ExtractedTransactionCandidate,
    TransactionExtractionService,
    extract_transaction_deterministic,
)

__all__ = [
    "AttachmentInspectionResult",
    "ClassificationResult",
    "EmailClassificationService",
    "EmailSyncService",
    "ExtractedTransactionCandidate",
    "GmailSyncResult",
    "TransactionExtractionService",
    "build_default_financial_query",
    "classify_email_content",
    "compute_record_content_hash",
    "compute_sha256",
    "extract_password_hint",
    "extract_transaction_deterministic",
    "filter_safe_headers",
    "inspect_attachment_bytes",
    "redact_sensitive_content",
]
