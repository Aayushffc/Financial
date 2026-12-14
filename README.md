# FinSight backend

The `Financial` project is the API and data-processing service for FinSight. It owns authentication, user-scoped financial records, the canonical transaction ledger, statement and email ingestion, account calculations, document search, and the AI assistant. The browser application is maintained separately in [`../Finance_FE/`](../Finance_FE/README.md).

This README is the backend contributor's start page. For the short system summary, see [Project overview](docs/PROJECT_OVERVIEW.md). For detailed product behavior and service internals, use the [backend documentation hub](docs/README.md).

## What the backend is responsible for

- Authenticate users and enforce user ownership on financial data.
- Store accounts, credit card details, transactions, categories, merchants, statement records, source evidence, documents, and background jobs in PostgreSQL.
- Parse CSV/PDF statements and reconcile statement rows with existing ledger transactions.
- Connect to Gmail using read-only OAuth, fetch financial messages, and process attachments and transaction candidates.
- Calculate balances, spending summaries, card utilization, recurring activity, and other structured results from ledger records.
- Index permitted document text and retrieve relevant passages for document questions.
- Run the LangGraph assistant with registered finance tools, persistent conversations, clarification handling, and optional MCP/evaluation interfaces.
- Run durable import and synchronization work in a separate worker process.

## Local development

### Requirements

- Python 3.13 or newer.
- PostgreSQL with the `vector` extension available for vector search.
- [`uv`](https://docs.astral.sh/uv/) for Python environment and command management.
- Optional credentials for Gmail OAuth, the language model, document embeddings, and remote tracing.

### Prepare the environment

Run commands from this `Financial/` directory:

```powershell
uv sync
Copy-Item .env.example .env
```

Edit `.env` for the local database and any integrations you intend to use. At minimum, configure `DATABASE_URL`, a development `SECRET_KEY`, `DEFAULT_CURRENCY`, and `DEFAULT_TIMEZONE`. Keep `.env` private and never copy its values into issues, documentation, or source control.

### Start the database schema and API

```powershell
uv run finance db check
uv run alembic upgrade head
uv run finance db current
uv run dev
```

The API defaults to `http://127.0.0.1:8000`. OpenAPI/Swagger is available at `/docs`; liveness and database health are exposed at `/api/v1/health` and `/api/v1/health/db`.

### Start the background worker

Open another terminal in `Financial/` and run:

```powershell
uv run finance worker
```

The worker is a separate, long-running process. It claims durable jobs from PostgreSQL and handles statement preview/import and Gmail backfill work. The API can accept and save a job while no worker is available, but the job remains queued until a worker can connect to the same database. The browser polls job status and can resume polling after navigation or reload.

For a single local processing pass, use `uv run finance worker --once`. For an optional liveness endpoint, use `uv run finance worker --health-server`; `/health` indicates that the worker process is alive, not that every dependency or queued job is healthy.

## Configuration

Settings are declared and validated in [`app/core/config.py`](app/core/config.py); the complete local template is [`.env.example`](.env.example). Common settings include:

| Setting group | Used for |
|---|---|
| `DATABASE_URL`, pool settings | PostgreSQL and SQLAlchemy/asyncpg connections |
| `SECRET_KEY`, `TOKEN_ENCRYPTION_KEY`, JWT settings | Signing login tokens and encrypting integration credentials |
| `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, redirect URI/scopes | Read-only Google OAuth and Gmail synchronization |
| `GROQ_API_KEY`, `LLM_MODEL` | Assistant planning/synthesis and selected optional extraction/classification fallbacks |
| `GEMINI_API_KEY`, embedding model/dimensions | Document embeddings and semantic/hybrid search |
| `DEFAULT_CURRENCY`, `DEFAULT_TIMEZONE` | New-user and presentation defaults |
| AI timeout, rate limits, and tool budgets | Bound assistant request work |
| `LANGCHAIN_*` | Optional local/remote graph tracing configuration |

Use the same stable token encryption key for API and worker processes when their `SECRET_KEY` values differ. Otherwise, a worker may not be able to decrypt credentials that the API saved. In hosted environments, set strong secrets independently of development defaults.

## Architecture at a glance

```text
Finance_FE browser
       │ authenticated HTTP /api/v1
       ▼
FastAPI routes → domain services → repositories → PostgreSQL + pgvector
       ▲                                      │
       └──────────── separate job worker ────┘
                              │
                 statement/Gmail processing
```

Routes validate and authorize requests. Domain services implement financial behavior and transaction boundaries. Repositories centralize persistence. Alembic migrations define deployed schema changes. The worker uses the same services and database as the API but runs as a separate process.

`Transaction` is the canonical ledger entry. `TransactionSource` records where the entry came from, such as a statement, email, assistant, or manual form. `TransactionMatch` records relationships between transactions and evidence. A statement can correct a matched transaction's amount and date. Exact financial totals come from SQL-backed ledger operations; RAG is used to locate and cite unstructured document wording.

## Main backend workflows

### Statements

CSV/PDF uploads and Gmail attachments go through a preview job. The preview parses metadata and rows, detects duplicates and possible matches, and reports warnings without committing ledger transactions. The user then submits the reviewed rows as a commit job. The worker writes the statement and selected ledger rows, attaches source evidence, updates eligible account snapshots, and optionally indexes statement text. Password-protected PDFs are decrypted in memory when a password is supplied; password input is not part of the saved statement record.

### Gmail synchronization

Users connect through read-only Google OAuth. The API records sync requests as jobs; a worker fetches messages, stores redacted message data and attachment metadata, and can classify/extract candidate financial activity. Extracted candidates can be reviewed before they become ledger transactions. Fetching email does not guarantee that every message is relevant or automatically promoted.

### Assistant, SQL, and document search

The assistant uses LangGraph to route a user-scoped question to registered finance tools and, when configured, a language model. SQL tools handle structured questions such as spending and balances. Document retrieval handles text questions such as fees and terms and can return source citations. Writing a transaction is a separate tool action with validation and account resolution. See the dedicated [assistant, LangGraph, MCP, evaluation, and security guide](docs/ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md).

### Recurring activity and account math

Recurring rules and detected transaction patterns produce forecasts, not scheduled withdrawals. Transfers and card settlements are modeled explicitly so spending reports can exclude movements that are not purchases. Card liabilities remain distinct from liquid account balances, and currencies are not silently combined using an exchange rate.

## Useful commands

```powershell
uv run finance config show       # sanitized configuration summary
uv run finance db check          # test the database connection
uv run finance db current        # show the current Alembic revision
uv run alembic upgrade head      # apply migrations
uv run finance worker --once     # process one available job
uv run ruff check .              # lint Python files
uv run mypy                      # run static type checks
uv run pytest                    # run backend tests
uv run langgraph dev             # start the local LangGraph development server
```

Use the checks relevant to a change. Database-backed integration/API tests may require the configured PostgreSQL database and external-service credentials; inspect test markers and fixtures before running them.

## Changing the database or an API contract

1. Update the domain model/service and its ownership, transaction, and idempotency behavior.
2. Create and review an Alembic migration when persisted schema changes.
3. Update request/response schemas and route/API behavior.
4. Update the frontend TypeScript contract and UI workflow if the browser-visible contract changes.
5. Update the focused architecture/workflow guide and API reference.
6. Run relevant checks and inspect migration output before deployment.

Do not use `create_all` as the production migration strategy. Apply migrations before serving code that requires the new schema.

## Deployment notes

For full-stack local or self-hosted server deployment using Docker Compose (PostgreSQL with `pgvector`, Alembic migrations, API, worker, and frontend), see the root [Docker & `.env` Setup Guide](../DOCKER_AND_ENV_SETUP.md) and [`../docker-compose.yml`](../docker-compose.yml).

The [Dockerfile](Dockerfile) builds the backend image (used by `migrate`, `api`, and `worker` in Compose; [`render.yaml`](render.yaml) is kept as a legacy Render reference). Deploy the API and worker from compatible code and configuration, with both pointed at the same database. Run migrations once before sending traffic to code that depends on them. The frontend is built separately in [`../Finance_FE/`](../Finance_FE/); set its public API URL and configure backend CORS and OAuth callbacks to match the actual frontend and backend domains.

The worker's health route is a liveness signal only. Monitor job status, error messages, database connectivity, and API logs as well. AI and Gmail features depend on configured external services; keyword document search and manual statement workflows have different dependencies and may remain available when an optional provider is down.

## Troubleshooting

| Symptom | First checks |
|---|---|
| Job stays `pending` | Confirm the worker process is running, reaches the same database, and uses compatible code/configuration. |
| Worker logs connection timeouts | Check `DATABASE_URL`, database availability/network access, TLS settings, and connection pool limits. |
| Statement preview fails | Inspect the job's stored error and preview validation; confirm file format, PDF password, and that the PDF contains selectable text. |
| A Gmail sync fails or reaches retry limits | Inspect job error details, Gmail API status/reason, OAuth state, and saved checkpoints before manually retrying. |
| AI returns no tool or asks for clarification | Check whether the relevant ledger/document data exists, then inspect assistant intent and tool trace. |
| Semantic search is unavailable | Confirm embedding credentials/model settings; keyword search may still work. |

Avoid placing passwords, OAuth tokens, full card numbers, raw financial emails, or complete statement contents in logs and support messages.

## Documentation map

- [Backend docs hub](docs/README.md) — guide index and system map.
- [Project overview](docs/PROJECT_OVERVIEW.md) — concise explanation of backend boundaries and core data flow.
- [Features and workflows](docs/FEATURES_AND_WORKFLOWS.md) — product behavior and source-of-truth rules.
- [Development guide](docs/DEVELOPMENT.md) — local setup, worker, integrations, LangGraph Studio, deployment, and checks.
- [HTTP API reference](docs/API_REFERENCE.md) — route inventory and API conventions.
- [Domain model](docs/domain-model.md) — entities, relationships, ownership, and ledger semantics.
- [Statement import](docs/STATEMENT_IMPORT_GUIDE.md) — CSV/PDF/Gmail statement workflow and reconciliation.
- [Gmail ingestion](docs/ARCHITECTURE_EMAIL_INGESTION.md) — OAuth, sync, extraction, jobs, and retention.
- [Ledger intelligence](docs/ARCHITECTURE_LEDGER_AND_TRANSACTION_INTELLIGENCE.md) — transaction sources, categorization, balances, and recurring rules.
- [Document intelligence and RAG](docs/ARCHITECTURE_RAG_AND_DOCUMENT_INTELLIGENCE.md) — indexing, retrieval, embeddings, and citations.
- [AI, LangGraph, MCP, and evaluation](docs/ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md) — assistant graph, tools, guardrails, and benchmarks.
- [End-to-end journey](docs/END_TO_END_JOURNEY_AND_API_TESTING.md) — walkthrough of a typical user journey and API workflows.

For the user-facing web application, see [`../Finance_FE/README.md`](../Finance_FE/README.md) and its [user guide](../Finance_FE/docs/USER_GUIDE.md).
