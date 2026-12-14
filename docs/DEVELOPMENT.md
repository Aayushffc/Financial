# Backend development guide

This guide covers local setup, configuration, the API process, the job worker, LangGraph development, migrations, and operational checks. For product behavior see [Features and workflows](FEATURES_AND_WORKFLOWS.md); for individual routes see the [API reference](API_REFERENCE.md).

## Requirements

- Python 3.13 or newer
- PostgreSQL with the `vector` extension available for document search
- [`uv`](https://docs.astral.sh/uv/)
- Node.js/npm for the separate frontend
- Optional external credentials: Gmail OAuth, Groq-compatible chat completions, Gemini embeddings, and LangSmith tracing

## Install and configure

Run commands from `Financial/`:

```powershell
uv sync
Copy-Item .env.example .env
```

Set at least `DATABASE_URL`, `SECRET_KEY`, `DEFAULT_CURRENCY`, and `DEFAULT_TIMEZONE`. Local defaults are suitable for development only. Configure `GROQ_API_KEY` for the LangGraph assistant and optional categorization fallback. Configure `GEMINI_API_KEY` for semantic/hybrid document retrieval and embedding. Gmail connection requires both `GMAIL_CLIENT_ID` and `GMAIL_CLIENT_SECRET`, plus a Google OAuth redirect URI matching the OAuth client.

The settings are defined and validated in [`app/core/config.py`](../app/core/config.py). The service accepts `postgres://`, `postgresql://`, and `postgresql+asyncpg://`; plain PostgreSQL URLs are normalized for SQLAlchemy/asyncpg. `sslmode` is translated to the asyncpg SSL option and unsupported libpq options are removed. In production, use a strong `SECRET_KEY` and a stable `TOKEN_ENCRYPTION_KEY` so encrypted OAuth credentials remain readable across restarts.

## Database and API

```powershell
uv run finance db check
uv run alembic upgrade head
uv run finance db current
uv run dev
```

`uv run dev` is the shortcut for the auto-reloading FastAPI server. Equivalent explicit commands are `uv run finance serve --reload` and `uv run uvicorn app.main:app --reload`. The API listens on `HOST`/`PORT` (defaults `127.0.0.1:8000`). Open `/docs` for generated OpenAPI documentation and `/api/v1/health` plus `/api/v1/health/db` for service/database checks.

Migrations live in [`alembic/versions/`](../alembic/versions/). Create migrations against the current model state, inspect generated SQL, and apply with `uv run alembic upgrade head`. Do not assume `create_all` is the production schema migration path.

## Background worker

The API persists durable jobs in `ingestion_jobs`; a separate worker claims them using database row locks (`FOR UPDATE SKIP LOCKED`). Start it in a second terminal:

```powershell
uv run finance worker
```

The worker handles Gmail sync/backfills and statement import jobs. It is safe to run multiple worker processes; job claims are coordinated through PostgreSQL. In production the Render Blueprint defines an API service and a worker service using the same image/environment. A queued job stays pending until a worker is available. The UI polls job status and can resume polling after navigation.

For a container health endpoint, run `uv run finance worker --health-server`; the worker binds the configured health port and reports `/health`. That endpoint indicates process liveness, not database/job correctness.

## LangGraph Studio

The graph is declared in [`langgraph.json`](../langgraph.json) as `financial_assistant` and exported from [`app/modules/agent/dev_graph.py`](../app/modules/agent/dev_graph.py). With the development dependency group installed:

```powershell
uv run langgraph dev
```

Provide `context.user_email` for an existing active user on each run. This is a development-only tenant selector; it is not an API authentication mechanism. The Studio graph opens its own SQLAlchemy sessions and resolves that user before executing tools. The normal FastAPI assistant instead injects the authenticated `User` and request session directly.

LangGraph Studio runs are separate from requests made to the web API. Studio shows graph runs locally. API runs can be sent to LangSmith when tracing settings are configured. Questions and retrieved financial evidence may be present in traces, so enable remote tracing only when that data handling is acceptable.

## External services and expected degradation

| Service | Used for | If not configured |
|---|---|---|
| Groq-compatible chat API | Assistant planning/synthesis, selected optional LLM fallbacks | The assistant can still route a few curated question shapes directly to tools; general questions require the key. |
| Gemini embedding API | Document indexing and semantic search | Keyword search still works. Hybrid search degrades to lexical evidence when embeddings are unavailable. |
| Gmail API | OAuth, email sync, Gmail attachment import | Manual CSV/PDF statement import remains available. |
| LangSmith | Optional tracing | Core API and graph execution remain local. |

## Checks and debugging

```powershell
uv run ruff check .
uv run mypy
uv run pytest
```

Run the checks relevant to a change. Useful debugging order: check `/health/db`; inspect API logs; inspect `ingestion_jobs` status/error and checkpoints; then inspect raw records, statement preview validation, transaction sources, or AI tool traces. Do not paste tokens, passwords, full card numbers, or raw sensitive emails into logs or tickets.

## Deployment

For self-hosted local-server deployment of the full stack (`db`, `migrate`, `api`, `worker`, `frontend`) via Docker Compose, see the [Docker & `.env` Setup Guide](../../DOCKER_AND_ENV_SETUP.md).

The API and worker run from the same [Dockerfile](../Dockerfile) against the same database. Run migrations once per deployment before routing traffic. Configure the frontend's public API base URL and the API's `CORS_ORIGINS`, `FRONTEND_URL`, and Gmail OAuth callback for the actual host/domains. See [backend README deployment notes](../README.md#deployment-notes) and [frontend README](../../Finance_FE/README.md#deployment). ([`render.yaml`](../render.yaml) remains as a legacy Render reference.)
