# Bank and credit card statement import

This guide documents the complete CSV/PDF statement workflow from file selection through ledger reconciliation and AI document search. Statements are supported for bank and credit card accounts; credit card rows use card-specific transaction semantics and cycle metadata.

## What the workflow changes

Preview is read-only. It parses rows, detects account/period/balance metadata, normalizes descriptions, suggests categories, checks totals, and identifies possible duplicates. The user can select the destination account, review transaction rows, and choose which rows to include.

**Approve N & Import** queues the reviewed rows for a single commit. It is both approval and persistence: included rows are written, excluded rows are not imported, the statement metadata is registered, balances may be updated, and document text can be indexed for the assistant. There is no separate “import without approval” action in the current UI. The server stores a durable job; the worker performs the work and the frontend polls for its result.

## End-to-end sequence

```mermaid
sequenceDiagram
    actor User
    participant FE as Statements page / wizard
    participant API as FastAPI
    participant DB as PostgreSQL
    participant Worker as Finance worker
    participant PDF as CSV/PDF parser
    participant RAG as Document indexing

    User->>FE: Choose CSV/PDF or Gmail attachment
    FE->>API: POST preview-job (or preview-attachment-job)
    API->>DB: Store STATEMENT_UPLOAD job and payload
    API-->>FE: 202 + job_id
    Worker->>DB: Claim pending job (FOR UPDATE SKIP LOCKED)
    Worker->>PDF: Parse bytes, decrypt PDF if password supplied
    PDF-->>Worker: Metadata, transaction rows, validation
    Worker->>DB: Save preview result/status
    FE->>API: Poll GET import/jobs/{job_id}
    API-->>FE: Preview rows and account suggestion
    User->>FE: Review account, included rows, balance and due-date fields
    FE->>API: POST commit-job
    API->>DB: Store reviewed commit payload as job
    FE->>API: Poll job status
    Worker->>DB: Create statement, merge/create transactions and sources
    Worker->>RAG: Index statement text when enabled and credentials available
    Worker->>DB: Commit and save result
    FE->>API: Poll completed job
    FE->>FE: Invalidate caches and show Imported Statements
```

## Input support

### CSV

The parser reads text/CSV bytes and attempts to identify common date, description/narration, debit/withdrawal, credit/deposit, amount, balance, reference, and currency columns. It also handles signed single-amount rows when a direction can be inferred. Unrecognized or incomplete rows can be returned as validation warnings or excluded from the preview. CSV input is not expected to be an arbitrary spreadsheet with unsupported custom layouts.

### PDF

The parser uses `pypdf` and extracts text in memory. It handles encrypted PDFs when the user supplies the password. A missing or incorrect password returns a `password_required` preview status with a user-facing message; the password is not saved into the statement record. After password entry the UI queues a new preview job.

PDF parsing first uses deterministic metadata and row/layout parsing. When **Use AI for more accurate extraction** is enabled, the parser may use the configured LLM fallback for layouts that cannot be reliably extracted by deterministic parsing. The fallback is assistive: the preview and balance validation remain reviewable before commit. PDFs with image-only scans require OCR support; text extraction alone cannot read pixels.

`pypdf` may log an optional `fontTools` warning for uncommon embedded CFF fonts. That warning is not itself an import failure. Check the later traceback or job error for the actual cause.

### Gmail attachments

The Statements page can open a synced Gmail PDF attachment directly. The attachment bytes are fetched from Gmail for processing; the UI does not ask the user to download and re-upload. Password retries use a background preview job. Attachment metadata and processing state are stored; raw PDF bytes are not written to a local file.

## Preview and validation

The preview service performs these steps without committing ledger data:

1. Decode the upload, compute SHA-256, determine CSV/PDF, and parse metadata/rows.
2. Return a password prompt if PDF decryption is required.
3. Detect bank versus credit card, currency, institution, last four digits, statement period, opening/closing balances, card due date, minimum due, and credit limit when available.
4. Match an existing account using an explicit selection and detected institution/number/type. A new account is only created later if the user chooses that path.
5. Normalize each row, infer direction/kind/payment method, categorize, and generate a stable source reference.
6. Check for an already imported file/source reference and possible existing transaction matches.
7. Compare parsed totals and balances and return any discrepancy/warnings for review.

File-hash or source-reference matches are idempotency signals. A preview can show prior rows as already imported and unchecked. The user can still review account mapping, metadata, and included rows before committing.

## Commit behavior

For every included row, commit resolves a merchant when possible and checks for an existing statement source with the same external reference. It then either:

- **Matches a ledger transaction:** updates amount/date from the statement, sets reconciled status, attaches a statement-line `TransactionSource`, and records a confirmed `TransactionMatch`. Existing richer description/source evidence is preserved where possible.
- **Creates a ledger transaction:** creates a reconciled transaction and a statement-line source.
- **Finds the exact statement row already imported:** skips it to avoid a duplicate.

The commit registers a statement record linked to the destination account. A closing balance can replace the account's current balance when the statement end is not older than `balance_as_of`. If there is no closing balance, eligible new statement rows can affect the account balance according to the balance anchor.

When both statement period boundaries are known, unmatched assistant-entered (`manual_nl`) transactions for that same account and period are removed because the statement is authoritative. This does not target manual-form entries or transactions already supported by another statement source. If a period boundary is missing, the cleanup is skipped. The response includes `removed_assistant_transactions` so the UI can explain the result.

When `index_rag` is enabled and the PDF bytes are available, commit also extracts and indexes statement text for fee/terms questions. This document index complements the ledger; it is not used to calculate balances or transaction totals.

## What the result counts mean

| Result field | Meaning |
|---|---|
| `created_transactions` | Included rows written as new canonical transactions |
| `matched_email_transactions` | Included statement rows merged onto an existing ledger transaction (the count can include non-email ledger matches) |
| `skipped_already_imported` | Rows skipped because an equivalent statement source already exists |
| `removed_assistant_transactions` | Assistant-created ledger rows in the complete statement period that were absent from the statement |
| `account_created` / `account_updated` | Whether account details or authoritative balance changed |
| `rag_document_id` / `embedded_chunks` | Statement text indexed for document search, when successful |

## Job lifecycle and troubleshooting

Statement jobs are `IngestionJob` rows with type `statement_upload`. The API queues a job and returns `202 Accepted`; a separate `uv run finance worker` process claims it. The frontend polls `/statements/import/jobs/{job_id}` and stores draft/job identifiers so it can resume after navigating away. On completion it invalidates statements, accounts, transactions, categories, merchants, dashboard, documents, and attachment queries.

If a job remains pending, check that the worker process is running and can connect to the same database as the API. If it fails, inspect its `error_message` and `error_details`; distinguish parser/password errors from commit validation, database errors, and optional RAG embedding failures. Confirm that the API and worker run the same code version.

Relevant code: [`statements.py`](../app/api/v1/endpoints/statements.py), [`statement_import_service.py`](../app/services/statement_import_service.py), [`statement_parser_service.py`](../app/services/statement_parser_service.py), [`StatementImportWizard.tsx`](../../Finance_FE/src/components/statements/StatementImportWizard.tsx), and [`statementImportApi.ts`](../../Finance_FE/src/lib/statementImportApi.ts).
