# Gmail Ingestion & Raw Persistence Architecture (Phase 2)

This document defines the database architecture, tenant-isolation constraints, content retention policy, job lifecycle, checkpointing, and recovery model for Gmail ingestion.

---

## 1. Entity Chain & Responsibilities

```text
User → FinancialConnection → EmailSync (1:1)
                           → IngestionJob (1:N) → RawFinancialRecord (1:N) → EmailAttachment (1:N)
```

| Model | Table | Single Responsibility |
| --- | --- | --- |
| `FinancialConnection` | `financial_connections` | Connected external account & encrypted OAuth credentials |
| `EmailSync` | `email_syncs` | Permanent 1:1 Gmail sync cursor (`last_history_id`, `initial_sync_lookback_days`, `initial_sync_completed_at`, `last_synced_at`) |
| `IngestionJob` | `ingestion_jobs` | Execution lifecycle (`pending → running → completed / partial_success / failed`), counters, `page_token_checkpoint`, and retry metadata |
| `RawFinancialRecord` | `raw_financial_records` | Durable redacted source evidence (`source_type`, `source_record_id`, `content_hash`, `retained_until`, classification, extracted payload) |
| `EmailAttachment` | `email_attachments` | Attachment metadata (`filename`, `mime_type`, `file_size`, `content_hash`, `is_password_protected`, generic `password_hint`, nullable `storage_location`) |

---

## 2. Entity Relationship Diagram

```mermaid
erDiagram
    USERS ||--o{ FINANCIAL_CONNECTIONS : owns
    USERS ||--o{ INGESTION_JOBS : initiates
    USERS ||--o{ RAW_FINANCIAL_RECORDS : owns

    FINANCIAL_CONNECTIONS ||--o| EMAIL_SYNCS : tracks_sync_state
    FINANCIAL_CONNECTIONS ||--o{ INGESTION_JOBS : executes
    FINANCIAL_CONNECTIONS ||--o{ RAW_FINANCIAL_RECORDS : sources

    EMAIL_SYNCS ||--o{ INGESTION_JOBS : initializes
    INGESTION_JOBS ||--o{ RAW_FINANCIAL_RECORDS : ingests
    RAW_FINANCIAL_RECORDS ||--o{ EMAIL_ATTACHMENTS : contains
```

---

## 3. Schema Invariants

1. **No Circular FK & No Duplicated Job State**
   - `email_syncs` holds only permanent connection-level sync state (`last_history_id`, `initial_sync_lookback_days`, `initial_sync_completed_at`, `last_synced_at`).
   - `page_token_checkpoint`, `status`, and error fields live solely on `ingestion_jobs`.
2. **Database-Enforced Tenant Isolation (Composite Foreign Keys)**
   - `financial_connections` exposes `UNIQUE (id, user_id)`; `email_syncs`, `ingestion_jobs`, and `raw_financial_records` enforce `FOREIGN KEY (connection_id, user_id) REFERENCES financial_connections (id, user_id)`.
   - `raw_financial_records` exposes `UNIQUE (id, user_id)`; `email_attachments` enforces `FOREIGN KEY (raw_financial_record_id, user_id) REFERENCES raw_financial_records (id, user_id)`.
3. **Source-Scoped Idempotency**
   - Every `RawFinancialRecord` carries `(source_type, source_record_id)` with partial unique indexes scoped by `(connection_id, source_type, source_record_id)` and `(user_id, source_type, source_record_id)` when `connection_id IS NULL`.
   - `content_hash` verifies integrity and detects identical raw payloads, without independently determining canonical transaction deduplication.
4. **Content Retention & Redaction**
   - Only allowlisted headers (`from`, `to`, `subject`, `date`, `message-id`) are retained in `raw_headers`.
   - Full 12–18 digit card/account sequences are masked to `XXXX1234` and PAN strings to `[REDACTED_PAN]` before persisting (`is_redacted = true`, `retained_until` set via `RAW_RECORD_RETENTION_DAYS`).
5. **Attachment Metadata & Security**
   - During Phase 2, `EmailAttachment.storage_location` remains `NULL` and `processing_status` starts as `pending`.
   - `EmailAttachment.password_hint` stores generic instructions only (never passwords, PAN, or Customer IDs).
