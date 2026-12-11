# Domain model

This document describes the models currently present in `app/models/`. Alembic migrations are the schema history and source for deployed PostgreSQL structure. There are no `Budget` or `FinancialGoal` models in the current code; recurring obligations are represented by `ScheduledSpend`.

## Principles

1. **Canonical facts and evidence are separate.** `Transaction` is the ledger fact; `TransactionSource` records its evidence/origin; `TransactionMatch` records a proposed or confirmed relationship.
2. **One owner boundary applies throughout.** User-scoped records carry `user_id`. Composite foreign keys on related data prevent a row owned by one user from referring to another user's account, transaction, statement, raw email, or document.
3. **Money uses decimal values.** Monetary amounts use `NUMERIC(14, 2)` and a currency code. Amounts are positive; direction carries sign semantics.
4. **Assets and liabilities stay distinct.** Bank/cash/wallet balances are liquid assets; credit card account balances are debt. They are summarized separately.
5. **Evidence channels remain idempotent.** Source-specific external references prevent the same imported email or statement row from being attached twice.

## Entity map

```mermaid
erDiagram
  USERS ||--o{ FINANCIAL_ACCOUNTS : owns
  FINANCIAL_ACCOUNTS ||--o| CREDIT_CARDS : card_details
  FINANCIAL_ACCOUNTS ||--o{ TRANSACTIONS : contains
  USERS ||--o{ TRANSACTION_SOURCES : owns
  TRANSACTIONS ||--o{ TRANSACTION_SOURCES : evidenced_by
  USERS ||--o{ TRANSACTION_MATCHES : owns
  TRANSACTIONS ||--o{ TRANSACTION_MATCHES : reconciled_by
  FINANCIAL_ACCOUNTS ||--o{ STATEMENTS : has
  STATEMENTS ||--o{ TRANSACTION_SOURCES : backs
  USERS ||--o{ TRANSFERS : owns
  TRANSACTIONS ||--o| TRANSFERS : paired_in
  USERS ||--o{ MERCHANTS : owns
  MERCHANTS ||--o{ MERCHANT_ALIASES : names
  MERCHANTS ||--o{ TRANSACTIONS : identifies
  USERS ||--o{ SCHEDULED_SPENDS : owns
  USERS ||--o{ FINANCIAL_CONNECTIONS : connects
  FINANCIAL_CONNECTIONS ||--o| OAUTH_CREDENTIALS : authenticates
  FINANCIAL_CONNECTIONS ||--o| EMAIL_SYNCS : cursor
  FINANCIAL_CONNECTIONS ||--o{ INGESTION_JOBS : runs
  INGESTION_JOBS ||--o{ RAW_FINANCIAL_RECORDS : discovers
  RAW_FINANCIAL_RECORDS ||--o{ EMAIL_ATTACHMENTS : describes
  USERS ||--o{ FINANCIAL_DOCUMENTS : indexes
  FINANCIAL_DOCUMENTS ||--o{ DOCUMENT_CHUNKS : splits_into
  USERS ||--o{ ASSISTANT_CONVERSATIONS : chats
  ASSISTANT_CONVERSATIONS ||--o{ ASSISTANT_MESSAGES : contains
```

## Active entities

| Entity | Responsibility | Key relationships and behavior |
|---|---|---|
| `User` | Authentication identity and default currency/timezone | Owns all tenant data; inactive users cannot use APIs/Studio tools. |
| `FinancialAccount` | Bank, cash, wallet, or credit-card account and current balance snapshot | Transactions/statements point to an account; `balance_as_of` anchors balance updates. |
| `CreditCard` | Card-specific issuer/network, last four digits, limit, cycle/due days | One-to-one extension of a credit-card account; never stores full PAN/CVV. |
| `Transaction` | Canonical money event | Has account, amount, direction, kind, status, merchant/category and notes. |
| `TransactionSource` | Provenance/evidence for a transaction | Source types include Gmail, bank/card statement line, assistant/manual, and CSV. Unique user/source/ref key. |
| `TransactionMatch` | Candidate or outcome of matching evidence/transactions | `suggested`, `confirmed`, `rejected`, or `auto_confirmed`, with confidence, rule, reason, and optional evidence refs. |
| `Statement` | Imported bank/card statement metadata and balance/period values | Unique per user/file hash; belongs to an account; sources and documents may link back to it. |
| `Transfer` | Paired movement between two accounts | Links outgoing/incoming transactions and transfer type; reversal is represented by compensating entries. |
| `Merchant` / `MerchantAlias` | Canonical payee and observed names | User-scoped merchant catalog supports normalization, matching, category defaults, and merges. |
| `ScheduledSpend` | Recurring rule or detected future item | Stores name, amount, frequency, pattern kind, direction, next due date, and active state. |
| `FinancialConnection` / `OAuthCredential` | Gmail connection and encrypted credential | OAuth credentials are encrypted; connection is user-scoped. |
| `EmailSync` | Per-connection sync cursor/settings | Stores durable Gmail history ID and sync metadata. |
| `IngestionJob` | Durable Gmail/statement work lifecycle | Stores job type/status, counters, checkpoint, retry, error, and worker payload/result data. |
| `RawFinancialRecord` | Fetched email evidence and extraction state | Stores external source ID, safe headers/body, classification, extraction payload and retention deadline. |
| `EmailAttachment` | Gmail attachment metadata/state | Records IDs, filename, type, size, hash, and processing status; does not store binary PDF bytes. |
| `FinancialDocument` / `DocumentChunk` | Cleaned document evidence and retrieval chunks | Supports user-scoped full-text/vector search with source/page/section metadata. |
| `AssistantConversation` / `AssistantMessage` | Persisted assistant dialogue and per-turn evidence | Stores title, context summary, messages, tool/source/citation/trace, grounding and token data. |

## Transaction semantics

`direction` is `debit` or `credit`; `kind` is `expense`, `income`, `refund`, `transfer`, or `card_payment`. `status` is `pending`, `posted`, or `reconciled`. Amount is positive. For a bank/cash/wallet account, debit reduces the balance and credit increases it. For a card account, debit increases debt and credit reduces debt.

Expense and income aggregation excludes internal `transfer` and `card_payment` kinds. Refund credits are represented separately and can be linked to their original expense. Do not infer that every credit is income or every debit is a purchase; use the `kind` field.

`TransactionSourceType` currently distinguishes `gmail_email`, `bank_statement_line`, `card_statement_line`, `manual_nl`, `manual_form`, and `csv_import`. In particular, assistant-created transactions use `manual_nl`; manual form rows use `manual_form`.

## Statement/ledger relationships

A `Statement` stores file hash/name, account, type, date period, opening/closing balances, totals, due date/minimum due, and processing status. Parsed rows are represented as canonical transactions and statement-line source rows. A row merged onto an existing transaction corrects amount/date from the statement and adds a confirmed match. Uncertain general candidate matching is stored separately for review.

If the statement period is complete, import can remove an assistant-origin transaction for the same account/period that the statement does not represent. It protects manual-form rows and transactions already carrying statement-line evidence. It skips this cleanup if period boundaries are missing.

## Document and assistant relationships

`FinancialDocument` stores cleaned searchable text and source metadata, not original uploaded PDF bytes. `DocumentChunk` stores chunk text, optional embedding, page, and section fields. `AssistantMessage` stores a response and evidence metadata so conversations can be inspected without rerunning the model.

## Migrations and code locations

Models live in [`app/models/`](../app/models/); schema changes are versioned in [`alembic/versions/`](../alembic/versions/). Service-level behavior is described in [ledger architecture](ARCHITECTURE_LEDGER_AND_TRANSACTION_INTELLIGENCE.md), [email ingestion](ARCHITECTURE_EMAIL_INGESTION.md), [RAG](ARCHITECTURE_RAG_AND_DOCUMENT_INTELLIGENCE.md), and [statement import](STATEMENT_IMPORT_GUIDE.md).
