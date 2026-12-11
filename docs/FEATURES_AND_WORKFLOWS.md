# Features and workflows

This is the product-level map of FinSight. It links visible features to their API and business logic. It describes implemented behavior, including where external services or the background worker are required.

## Product areas

| Area | What it does | Main implementation |
|---|---|---|
| Overview | Shows balances, income/expense trends, category totals, recent activity, and recurring signals. | `GET /insights/dashboard`; `InsightsService`; `Finance_FE/src/app/page.tsx` |
| Accounts | Stores bank, cash, wallet, and card accounts; keeps card debt separate from liquid assets. | `/accounts`, `/credit-cards`; account and card services |
| Transactions | Canonical ledger, filters, transaction details, normalization, merchant resolution, and categories. | `/transactions`, `/merchants`, `/categories`; `TransactionService` |
| Transfers | Records own-account moves and card settlements as linked ledger entries. | `/transfers`; `TransferService` |
| Statements | Parses bank/card CSV or PDF, previews rows, reconciles/imports, updates balances, and indexes document evidence. | `/statements/import/*`; `StatementImportService` |
| Connections | Connects Gmail read-only, fetches financial email evidence, and monitors sync jobs. | `/integrations`, `/ingestion`; `IntegrationService`, `EmailSyncService` |
| Review Queue | Reviews extracted email candidates and uncertain transaction matches before ledger promotion or reconciliation. | `/ingestion/records`, `/transaction-matches`; `review-queue` page |
| Recurring | Detects recurring merchants and projects expected future inflows/outflows. | `/recurring`; `ScheduledSpendService` |
| Documents | Stores cleaned financial document text/chunks and supports search with citations. | `/documents`; `DocumentIntelligenceService`, RAG services |
| AI Assistant | Answers through user-scoped SQL tools and document RAG, retains chat history, can record a transaction when asked. | `/assistant`; LangGraph and `ConversationService` |
| Evaluation | Runs curated agent and retrieval checks and reports tool/grounding/latency metrics. | `/evaluation`; `EvaluationService` |
| MCP | Exposes a subset of read-only financial tools as MCP tools, resources, and prompts. | `/mcp/manifest`, standalone `app.modules.mcp` |

The frontend presents these areas as routes in the left navigation. The frontend guide contains user-facing steps and current tabs: [`Finance_FE/docs/USER_GUIDE.md`](../../Finance_FE/docs/USER_GUIDE.md).

## Source of truth and evidence

`Transaction` is the canonical ledger row. A `TransactionSource` explains how it was learned: manual form, assistant, email, or statement. More than one source can support the same transaction. `TransactionMatch` captures a proposed or confirmed relationship between ledger rows and evidence. A statement row is strong evidence; a Gmail alert is an earlier observation that may be corrected by the statement.

The system does not treat a document embedding as a financial total. It uses SQL for balances, transaction sums, card utilization, and recurring forecasts. RAG retrieves text passages for questions such as fees, terms, and statement wording. The assistant can combine both, and reports which source types it used.

## Core finance rules

- Amounts are positive decimals. `direction` determines money flow; `kind` determines purpose.
- Bank/cash/wallet balances are assets. Credit card account balances represent debt and are reported separately from liquid assets.
- Expense summaries omit `transfer` and `card_payment` entries so moving money or paying a card bill does not count as purchases.
- A refund remains an explicit credit and can be matched to its original purchase.
- Currency is stored per account and transaction. Totals are not silently converted between currencies; responses can report each currency separately.
- Card cycles use card configuration and statement data. Exact cycle and due-date behavior is implemented in `CreditCardService`.
- Account balance updates are anchored by `balance_as_of`; statement closing balances can replace a snapshot when the statement is not older than the current snapshot.

For tables and relationships see [Domain model](domain-model.md). For ledger math and matching see [Ledger architecture](ARCHITECTURE_LEDGER_AND_TRANSACTION_INTELLIGENCE.md).

## Transactions from multiple sources

1. Manual form or assistant capture creates a ledger transaction and a source record.
2. Gmail sync saves a redacted email record. Classification/extraction may produce a transaction candidate; the Review Queue is available for user review.
3. Statement preview parses a complete statement and compares rows against known source IDs and candidate ledger transactions.
4. Commit creates statement-backed transactions for new rows or attaches statement provenance to matched transactions. Statement amounts/dates take priority during a confirmed merge.
5. Matching/reconciliation and analytics operate on canonical transactions, not each copy of the raw evidence.

Assistant-recorded entries are tagged `manual_nl`. During import of a statement with both period boundaries, unmatched `manual_nl` transactions for the selected account and period are removed as absent from the authoritative statement. Manually entered form transactions and transactions already linked to statement evidence are not candidates for this cleanup. The import response reports the number removed. If period dates are missing, this cleanup is skipped.

## AI behavior and boundaries

- The assistant uses a compiled LangGraph workflow with a planner, tool executor, and finalizer. Curated common questions can take a deterministic route before calling the model.
- Read-only registered tools expose account/card summaries, spending summaries/comparisons, transaction search, recurring forecasts, reconciliation/review status, merchant summaries, and document search.
- `record_transaction` is a separate write tool. It requires transaction fields, resolves the target account, creates a canonical transaction, and updates the account balance according to service rules.
- Every tool is executed using the authenticated user's scope. Tool arguments cannot select a different `user_id`.
- The assistant has tool-call and time budgets. Successful tool results are returned as grounded answers; if final synthesis is unavailable after a successful query, the graph can fall back to a verified tool result.
- Follow-ups in a conversation use saved messages and a compact context summary. An underspecified follow-up without usable history requests clarification instead of guessing.
- Responses may include SQL/RAG intent, tools used, citations, warnings, confidence, token use, and optional trace items.

See [AI and LangGraph](ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md) for the graph and [RAG architecture](ARCHITECTURE_RAG_AND_DOCUMENT_INTELLIGENCE.md) for citations and retrieval.

## Background jobs

The API records queued work in `ingestion_jobs`. A separate worker claims jobs and stores status, counters, retry information, and errors. The statement UI always uses background jobs for parsing and commit. Gmail backfills also use the worker. A queued request returning `202 Accepted` means it was accepted, not finished. The client polls for completion; job output contains either a preview or commit result.

Run `uv run finance worker` locally alongside the API. Deployment must run an always-on worker service. See [Development guide](DEVELOPMENT.md) and [statement import](STATEMENT_IMPORT_GUIDE.md).

## External-service requirements

| Feature | Required configuration |
|---|---|
| Login and core finance API | PostgreSQL, `SECRET_KEY` |
| Gmail connect/sync | Google OAuth client ID/secret and redirect URI |
| General AI assistant planning/synthesis | `GROQ_API_KEY` |
| PDF/text document embeddings and semantic/hybrid retrieval | `GEMINI_API_KEY` |
| Background imports and backfills | Running PostgreSQL-backed worker |
| Remote tracing | Optional LangSmith settings |

The product can still use keyword RAG when embedding credentials are unavailable. It should not invent missing ledger or document data; gaps are surfaced through empty results, warnings, or clarification.
