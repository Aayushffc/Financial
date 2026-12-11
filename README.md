# FinSight AI backend

FastAPI and PostgreSQL backend for the FinSight personal finance application. It owns authentication, accounts/cards, the transaction ledger, Gmail ingestion, CSV/PDF statements, reconciliation, recurring forecasts, document RAG, LangGraph assistant tools, MCP discovery, and evaluation.

## Documentation

- [Backend docs hub](docs/README.md)
- [Development and environment guide](docs/DEVELOPMENT.md)
- [Features and workflows](docs/FEATURES_AND_WORKFLOWS.md)
- [HTTP API reference](docs/API_REFERENCE.md)
- [Domain model](docs/domain-model.md)
- [Statement import](docs/STATEMENT_IMPORT_GUIDE.md)
- [Gmail ingestion](docs/ARCHITECTURE_EMAIL_INGESTION.md)
- [Ledger intelligence](docs/ARCHITECTURE_LEDGER_AND_TRANSACTION_INTELLIGENCE.md)
- [RAG/document processing](docs/ARCHITECTURE_RAG_AND_DOCUMENT_INTELLIGENCE.md)
- [AI/LangGraph/MCP/evaluation](docs/ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md)

## Requirements and local startup

Requirements: Python 3.13+, PostgreSQL, and [`uv`](https://docs.astral.sh/uv/). Run these commands from this directory:

```powershell
uv sync
Copy-Item .env.example .env
# Edit .env: set DATABASE_URL and a development SECRET_KEY.
uv run finance db check
uv run alembic upgrade head
uv run dev
```

The API listens at `http://127.0.0.1:8000`; OpenAPI UI is at `/docs`. Start a second process for durable imports and Gmail backfills:

```powershell
uv run finance worker
```

Without a running worker, queued jobs remain pending. The worker and API must share the same database and compatible application version.

For the browser app, see [`../Finance_FE/README.md`](../Finance_FE/README.md). The monorepo startup entry point is [`../README.md`](../README.md).

## Configuration

`app/core/config.py` defines typed settings and production validations. Important variables in `.env.example` include:

- `DATABASE_URL`, connection pool settings, and `DB_ECHO`.
- `SECRET_KEY`, `TOKEN_ENCRYPTION_KEY`, JWT expiry.
- `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, redirect URI, scope, lookback, and raw-record retention.
- `GROQ_API_KEY`/`LLM_MODEL` for assistant planning and synthesis.
- `GEMINI_API_KEY`/`EMBEDDING_MODEL`/dimensions for document embeddings.
- AI rate limit, tool-call budget, timeout, default currency, and timezone.
- Optional `LANGCHAIN_*` tracing settings.

Do not commit `.env`. In production use strong generated secrets. If API and worker have different `SECRET_KEY` values, set the same stable `TOKEN_ENCRYPTION_KEY` for both so the worker can decrypt OAuth credentials encrypted by the API.

## Useful commands

```powershell
uv run finance db check       # verify database connection
uv run finance db current     # show Alembic revision
uv run alembic upgrade head   # apply migrations
uv run finance config show    # print sanitized config summary
uv run finance worker --once  # process one available job and exit
uv run langgraph dev          # local LangGraph Studio server
uv run ruff check .
uv run mypy
uv run pytest
```

## Deployment shape

`Dockerfile` builds the API runtime. `render.yaml` declares separate Render API and worker services using the same image. The API health check is `/api/v1/health`; the worker health check is `/health`. The worker health response checks process liveness only. Configure `DATABASE_URL` on both, `CORS_ORIGINS` and `FRONTEND_URL` for the deployed UI, Google OAuth credentials/callback if Gmail is enabled, and a shared `TOKEN_ENCRYPTION_KEY` when service-level `SECRET_KEY`s differ. Run migrations once before serving new code.

The frontend is deployed independently (for example, on Vercel). Configure its `NEXT_PUBLIC_API_BASE_URL` and `NEXT_PUBLIC_API_V1_PREFIX`; configure backend CORS and OAuth redirect values to match the actual UI domain.

See [Deployment and worker operations](docs/DEVELOPMENT.md#deployment) for fuller guidance.
