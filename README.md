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
   uv sync --extra dev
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

## Quality Checks

```bash
uv run pytest
uv run ruff check .
uv run mypy
```
