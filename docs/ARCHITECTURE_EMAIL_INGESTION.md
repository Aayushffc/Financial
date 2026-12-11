# Gmail connections and email ingestion

Gmail is an optional read-only evidence source. OAuth and sync are separate from the canonical transaction ledger: fetched messages are stored as raw financial records, then classified/extracted/reviewed before a transaction is promoted or matched.

## OAuth and connection lifecycle

1. The signed OAuth state binds a short-lived CSRF nonce and the initiating user.
2. The API exchanges the authorization code, encrypts access/refresh credentials with Fernet, and stores a `FinancialConnection` plus `OAuthCredential`.
3. Gmail scopes request read-only access. Token refresh is performed by the integration client when needed.
4. `verify` checks the live Gmail profile. Disconnect attempts token revocation, scrubs stored credentials, and marks the connection disconnected.

`GMAIL_CLIENT_ID` and `GMAIL_CLIENT_SECRET` must be configured together. `GMAIL_REDIRECT_URI` must exactly match the URI registered with Google and the app route `/api/v1/integrations/gmail/callback`. OAuth credential encryption uses `TOKEN_ENCRYPTION_KEY` when set or a derived key from `SECRET_KEY`; production should keep a stable strong key.

## Sync modes and jobs

`EmailSyncService` supports an initial/lookback query and incremental history-based sync when a Gmail `historyId` cursor is available. Full backfill requests can fetch paginated results and checkpoint page progress. Source message identifiers make repeated syncs idempotent. `EmailSync` stores durable connection-level cursor state; each attempt and its counters/checkpoints live in `IngestionJob`.

The synchronous sync endpoint is useful for bounded requests. Large/full backfills are queued and need `uv run finance worker`. The worker atomically claims `pending`, retryable `failed`, or stale `running` work with PostgreSQL `FOR UPDATE SKIP LOCKED`, processes it, and updates status/counters. Failed jobs can be retried from their saved checkpoint. The worker health endpoint is a liveness check, not proof that a particular job completed.

## Message and attachment stages

```mermaid
stateDiagram-v2
  [*] --> fetched
  fetched --> classified: classify message
  fetched --> ignored: OTP/noise shortcut
  classified --> extracted: deterministic extraction succeeds
  classified --> failed: extraction failure
  classified --> ignored: promotional/irrelevant
  failed --> extracted: explicit retry succeeds
```

`EmailClassificationService` marks message purpose (for example bank/card alert, statement/bill, promotional, OTP, ignored). `TransactionExtractionService` extracts candidate amount/date/direction/account/payment/merchant data using deterministic parsing and optional Groq fallback. Extraction does not mean the raw email is already a canonical transaction; the Review Queue and promotion/matching logic govern that transition.

`RawFinancialRecord` stores message metadata/body/extraction state under a retention deadline. `EmailAttachment` stores metadata and processing state, not a local binary file. Attachment inspection or statement preview fetches bytes from Gmail into memory, calculates a hash, detects format/encryption, and discards the raw bytes after processing. A password is supplied for the individual operation and should not be persisted as attachment metadata.

## Data ownership and isolation

Connections, credentials, sync state, jobs, raw records, and attachments are user-scoped. Composite foreign keys keep child rows under the same user as their parent. Every API read/write uses `CurrentUser`; caller-provided IDs are checked against that user. External Gmail identifiers are not treated as authorization.

Retention duration is configured with `RAW_RECORD_RETENTION_DAYS`. Stored headers/body are processed through redaction/allowlisting helpers. Do not add credential, OTP, full PAN/CVV, or PDF password fields to logs. The raw email store is evidence with a lifecycle, not a permanent substitute for the canonical ledger.

## Troubleshooting

1. Check connection status and call `/integrations/{id}/verify`.
2. Inspect `/ingestion/sync-state/{connection_id}` and the latest `/ingestion/jobs` entry.
3. For a job, check status, error, counters, and checkpoint before retrying.
4. Inspect a raw record's classification and processing status; run classify/extract/retry only for the intended scope.
5. For missing ledger transactions, check extraction result and the Review Queue. For a Gmail statement PDF, use the Statements page attachment flow; for plain document Q&A, promote/index through Documents.

Implementation: [`integration_service.py`](../app/services/integration_service.py), [`email_sync_service.py`](../app/services/ingestion/email_sync_service.py), [`email_classification_service.py`](../app/services/ingestion/email_classification_service.py), [`transaction_extraction_service.py`](../app/services/ingestion/transaction_extraction_service.py), [`attachment_inspector.py`](../app/services/ingestion/attachment_inspector.py), and [`gmail_sync_worker.py`](../app/services/ingestion/gmail_sync_worker.py).

For the table constraints and indexes, see [Gmail persistence model](gmail-ingestion.md). For background worker setup see [Development](DEVELOPMENT.md#background-worker).
