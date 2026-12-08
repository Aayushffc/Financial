# Email Ingestion & Attachment Intelligence Architecture

FinSight AI connects read-only to Gmail via OAuth2, synchronizes financial messages incrementally, filters out noise/OTPs, extracts transaction candidates, and inspects PDF/CSV attachments strictly in memory without persisting raw binary files.

---

## End-to-End Ingestion Pipeline

```mermaid
flowchart TB
    O["GET /integrations/gmail/connect"] --> CB["GET /integrations/gmail/callback"]
    CB --> FC["FinancialConnection + Encrypted OAuthCredential"]
    FC --> SYNC["POST /ingestion/gmail/sync"]

    subgraph SyncEngine["EmailSyncService"]
        JOB["Create IngestionJob (running)"]
        MODE{"Has historyId & !full_sync?"}
        MODE -->|Yes| HIST["Gmail history.list (incremental)"]
        MODE -->|No| QUERY["Gmail messages.list (financial queries + lookback_days)"]
        HIST --> DEDUP{"Already stored source_message_id?"}
        QUERY --> DEDUP
        DEDUP -->|Yes| SKIP["Increment skipped_existing_count"]
        DEDUP -->|No| SAVE["Save RawFinancialRecord + EmailAttachment metadata"]
    end

    SAVE --> CLS["EmailClassificationService"]
    CLS -->|"transactional / bill_or_statement"| EXT["TransactionExtractionService (Regex + Optional Groq Fallback)"]
    CLS -->|"otp / promotional / ignored"| IGN["Mark classification & skip extraction"]
    SAVE --> ATT["POST /ingestion/records/{id}/attachments/{att_id}/inspect"]
    ATT --> RAM["Download Bytes in RAM -> SHA-256 -> pypdf Metadata -> Discard Bytes"]
```

---

## Core Data Models

| Model | File | Purpose |
|---|---|---|
| `FinancialConnection` | [financial_connection.py](file:///d:/FDE_Training/Financial/app/models/financial_connection.py) | Stores Gmail account email, status (`connected`, `disconnected`, `error`), and tenant ownership |
| `OAuthCredential` | [oauth_credential.py](file:///d:/FDE_Training/Financial/app/models/oauth_credential.py) | Stores Fernet-encrypted `access_token` and `refresh_token` with expiry timestamp |
| `EmailSync` | [email_sync.py](file:///d:/FDE_Training/Financial/app/models/email_sync.py) | 1:1 sync state tracking `last_history_id`, `sync_query`, `initial_sync_lookback_days`, and `last_synced_at` |
| `IngestionJob` | [ingestion_job.py](file:///d:/FDE_Training/Financial/app/models/ingestion_job.py) | Tracks job status, per-stage counters, and `page_token_checkpoint` for resumable retries |
| `RawFinancialRecord` | [raw_financial_record.py](file:///d:/FDE_Training/Financial/app/models/raw_financial_record.py) | Idempotent raw email store (`source_message_id`, headers, snippet/body, classification, extracted JSON) |
| `EmailAttachment` | [email_attachment.py](file:///d:/FDE_Training/Financial/app/models/email_attachment.py) | Attachment metadata only (`filename`, `mime_type`, `file_size`, `content_hash`, `is_password_protected`, `password_hint`) |

---

## Pipeline Stages & State Transitions

```mermaid
stateDiagram-v2
    [*] --> fetched: Email stored in RawFinancialRecord
    fetched --> classified: EmailClassificationService
    classified --> extracted: TransactionExtractionService (success)
    classified --> ignored: OTP / promotional / noise
    classified --> failed: Extraction error
    failed --> extracted: POST /ingestion/records/retry-failed
```

### Security & Storage Principles
1. **Read-Only Gmail Scope**: Requests `https://www.googleapis.com/auth/gmail.readonly` only.
2. **Signed OAuth State**: `create_oauth_state` signs a 10-minute expiring HMAC token containing `user_id` and nonce to prevent CSRF.
3. **Encrypted Credentials at Rest**: Tokens are encrypted with `Fernet` using `TOKEN_ENCRYPTION_KEY` (or a SHA-256-derived key from `SECRET_KEY` when `TOKEN_ENCRYPTION_KEY` is unset).
4. **No Binary File Storage**: Attachments inspected via `attachment_inspector.py` are fetched into RAM only to compute `SHA-256` hashes, detect PDF encryption/password hints, and inspect structure — binary payloads are discarded immediately.

---

## Key Service Modules
- [integration_service.py](file:///d:/FDE_Training/Financial/app/services/integration_service.py) — OAuth flow, live profile verification, token refresh, and revocation.
- [email_sync_service.py](file:///d:/FDE_Training/Financial/app/services/ingestion/email_sync_service.py) — Incremental `historyId` / query sync, checkpointed retries, and attachment inspection.
- [email_classification_service.py](file:///d:/FDE_Training/Financial/app/services/ingestion/email_classification_service.py) — Classifies raw emails before extraction or RAG promotion.
- [transaction_extraction_service.py](file:///d:/FDE_Training/Financial/app/services/ingestion/transaction_extraction_service.py) — Deterministic parser with optional Groq structured JSON fallback (`use_llm_fallback`).
- [attachment_inspector.py](file:///d:/FDE_Training/Financial/app/services/ingestion/attachment_inspector.py) — In-memory inspection for PDFs and tabular attachments.
