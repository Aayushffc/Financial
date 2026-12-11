# Financial Tracker API

A FastAPI + PostgreSQL backend for personal finance tracking, Gmail statement & alert ingestion, duplicate-aware spend capture, credit card billing cycle management, and agentic financial insights.

## Planned Capabilities

- **Email & Statement Ingestion**: Sync bank alerts, credit card alerts, and monthly statements from Gmail.
- **Self-Transfer Detection**: Separate internal transfers between your own bank accounts from actual spending.
- **Credit Card Tracking**: Track billing cycle durations, statement amounts, utilization, and upcoming due dates across all cards.
- **Natural-Language Spend Capture**: Log quick entries (e.g., `"500 on fries"`) with automatic category, meal/time-of-day context, and payment mode inference.
- **Smart Deduplication**: Reconcile manual entries (cash/UPI) against incoming bank or credit card emails to prevent double counting.
- **Budgets, Scheduled Spends & Advisor**: Track total bank balances, recurring/scheduled spends, budget variance, savings, spending habits, predictions, and purchase-decision guidance.

## Project Structure

```text
.
├── alembic/                  # Database migrations (async PostgreSQL)
├── app/
│   ├── agents/               # AI spend parser, deduplicator, financial advisor
│   ├── api/                  # FastAPI dependencies and versioned routers (v1)
│   ├── core/                 # Settings, logging, security, exceptions
│   ├── db/                   # SQLAlchemy declarative base and async session setup
│   ├── infra/                # External integrations (Gmail, LLM clients)
│   ├── models/               # SQLAlchemy ORM models
│   ├── repositories/         # Data-access layer
│   ├── schemas/              # Pydantic request/response schemas
│   ├── services/             # Business logic
│   ├── utils/                # Shared date/time and money helpers
│   └── main.py               # FastAPI application entrypoint
├── docs/                     # Architecture, domain, and API documentation
├── tests/                    # Pytest unit, integration, and API test suites
├── .env.example              # Environment variable template
├── alembic.ini               # Alembic configuration
└── pyproject.toml            # Project dependencies and tooling config
```

## Prerequisites

- Python `>=3.13`
- PostgreSQL
- [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`

## Local Setup

1. **Install dependencies**

   ```bash
   uv sync
   ```

2. **Configure environment variables**

   ```bash
   cp .env.example .env
   ```

   Update `DATABASE_URL` and API credentials in `.env`.

3. **Run database migrations**

   ```bash
   uv run alembic upgrade head
   ```

4. **Start the development server**

   ```bash
   uv run dev
   ```

5. **Start the Gmail backfill worker in a second terminal**

   ```bash
   uv run finance worker
   ```

   Queue a full Gmail backfill with `POST /api/v1/ingestion/gmail/sync/jobs` and poll
   `GET /api/v1/ingestion/jobs/{job_id}` for status and message counts. The backfill uses
   the configured Gmail search query and continues through all matching pages; the existing
   `POST /api/v1/ingestion/gmail/sync` endpoint remains synchronous and capped at 500 messages.

## LangGraph Studio (local development)

The project includes a LangGraph CLI graph for local assistant development. `uv sync` installs
the default development dependency group, including the CLI. Configure `.env`, activate the
project environment, then run:

```bash
uv sync
langgraph dev
```

For each graph run, provide `context.user_email` with the email of an existing, active
FinSight user. This scopes the database tools to that user's financial data; it is not a
permanent environment setting. The graph connects to the configured PostgreSQL database and
requires the same AI credentials as the API, such as `GROQ_API_KEY` and, for document RAG,
`GEMINI_API_KEY`.

Studio's canvas exposes the assistant workflow as `initialize`, `planner`, `execute_tools`,
and `finalize` nodes. Tool calls are grouped in `execute_tools`. Requests sent to the FastAPI
chat endpoint do not appear as runs in the local LangGraph Dev server: the API invokes the
same workflow directly. The API's LangGraph runs are sent to LangSmith when tracing is enabled
and the credentials are valid. Local `.env` values are loaded into the process environment
without overriding values already set by the shell.

LangSmith tracing is enabled by the `LANGCHAIN_*` settings in `.env`. Traces may contain
questions and financial context sent through the assistant; only enable remote tracing if
that data handling is acceptable for your account.

## Render Deployment

The backend includes a `Dockerfile` and `render.yaml` Blueprint for two Render Web Services:

- **API** runs `uvicorn` and uses `/api/v1/health` for its health check.
- **Worker** runs the PostgreSQL-backed job poller and a lightweight `/health` HTTP endpoint
  on Render's `PORT`.

To deploy:

1. Connect the backend repository to Render and deploy using the Blueprint in `render.yaml`.
   Both services use the same Docker image and shared environment variable group. Render
   generates a `SECRET_KEY` for each service; the API's key is used for signing its tokens.
2. Set `DATABASE_URL` to your Neon PostgreSQL connection string when prompted for each
   service. Use Neon's pooled connection string for these long-running services and include
   `sslmode=require`; the application normalizes Neon/libpq URL parameters for `asyncpg`.
3. The Blueprint sets `CORS_ORIGINS` to
   `["https://finance-fe-seven.vercel.app"]` and `FRONTEND_URL` to
   `https://finance-fe-seven.vercel.app`. These are the frontend origin, not the API or
   worker URL. If the frontend domain changes, update both values in Render's API service
   Environment settings and in this Blueprint.
4. Configure any needed API credentials in the shared environment group or on both services.
   `GMAIL_CLIENT_ID` and `GMAIL_CLIENT_SECRET` must be set together. Set
   `GMAIL_REDIRECT_URI` to the API service's public URL plus
   `/api/v1/integrations/gmail/callback` when Gmail integration is enabled.
5. After setting the environment variables, run migrations once from the API service shell:

   ```bash
   uv run --no-sync finance db migrate
   ```

Use an always-on Render instance for the worker so it can continuously poll for jobs. The
worker health endpoint reports process liveness; it does not replace checking the database.
The API also exposes `/api/v1/health/db` for database connectivity checks.

If a service still fails the production `SECRET_KEY` validation after a Blueprint sync,
check its Environment settings for an existing service-level `SECRET_KEY`. Render preserves
existing values during Blueprint sync, so remove an old weak value or replace it with a
random value of at least 16 characters, then redeploy. The service-level value takes
precedence over any environment group value.

## Quality Checks

```bash
uv run pytest
uv run ruff check .
uv run mypy
```
