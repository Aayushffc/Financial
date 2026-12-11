# Gmail ingestion data model

This is the persistence-focused companion to [Gmail architecture](ARCHITECTURE_EMAIL_INGESTION.md). The schema and constraints are defined in [`app/models/`](../app/models/) and Alembic migrations.

## Entity chain

```mermaid
erDiagram
  USERS ||--o{ FINANCIAL_CONNECTIONS : owns
  FINANCIAL_CONNECTIONS ||--|| OAUTH_CREDENTIALS : authenticates
  FINANCIAL_CONNECTIONS ||--o| EMAIL_SYNCS : cursor
  FINANCIAL_CONNECTIONS ||--o{ INGESTION_JOBS : runs
  USERS ||--o{ INGESTION_JOBS : owns
  FINANCIAL_CONNECTIONS ||--o{ RAW_FINANCIAL_RECORDS : receives
  INGESTION_JOBS ||--o{ RAW_FINANCIAL_RECORDS : discovers
  RAW_FINANCIAL_RECORDS ||--o{ EMAIL_ATTACHMENTS : describes
```

| Model/table | Responsibility | Important fields |
|---|---|---|
| `FinancialConnection` / `financial_connections` | User's provider/account connection and status | user, provider, external email, connection status |
| `OAuthCredential` / `oauth_credentials` | Encrypted access/refresh tokens and expiry | connection/user scope, encrypted tokens, expiry |
| `EmailSync` / `email_syncs` | Durable per-connection sync cursor | last Gmail history ID, query/lookback and sync timestamps |
| `IngestionJob` / `ingestion_jobs` | Attempt lifecycle, progress and retry | job type/status, page checkpoint, counters, retry/error data |
| `RawFinancialRecord` / `raw_financial_records` | Idempotent fetched email evidence | source IDs, allowlisted headers, redacted body, classification, extraction payload/status, retention timestamp |
| `EmailAttachment` / `email_attachments` | Attachment metadata and processing state | Gmail attachment ID, filename, MIME type, size, hash, protected flag, status |

## Invariants

- Records are scoped by `user_id`; composite foreign keys enforce that child rows belong to the same owner as their connection/job/record.
- Source identifiers are unique in their connection/user scope, so resyncing a message does not create a second raw row.
- `content_hash` is useful for integrity and equality checks but is not by itself the canonical transaction deduplication key.
- `EmailSync` stores the durable per-connection cursor. Retry checkpoint and attempt status belong to `IngestionJob`, so progress can be resumed without overloading connection state.
- `retained_until` is stamped using `RAW_RECORD_RETENTION_DAYS`. This timestamp records the retention deadline; the current app flow does not run a scheduled purge, so deployment/operations must provide deletion if policy requires automatic removal. Email parsing uses allowlisted headers/redaction helpers; attachment bytes are fetched and processed in memory rather than stored in `EmailAttachment`.
- Password hints are generic instructions only. Passwords and full payment credentials do not belong in these tables.

## Status ownership

There are separate state machines: the Gmail connection can be connected/disconnected/error; an ingestion job can be pending/running/completed/partial/failed; a raw record can move through fetched/classified/extracted/linked/ignored/failed; and an attachment has its own inspection/indexing status. A completed sync job does not imply every raw record became a transaction.

For workflow stages, retries, security, and operational diagnosis see [Gmail ingestion architecture](ARCHITECTURE_EMAIL_INGESTION.md).
