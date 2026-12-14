# FinSight Docker & `.env` Setup Guide (Local Server Self-Hosting)

This guide explains how to run the complete **FinSight** stack (**PostgreSQL + pgvector**, **Alembic migrations**, **FastAPI API**, **Background Worker**, and **Next.js Frontend**) on a local machine or self-hosted server using Docker Compose.

---

## 1. Container Architecture

```mermaid
flowchart LR
  Browser["Browser (User Device)"] -->|HTTP :3000| FE["frontend (Next.js standalone)"]
  Browser -->|HTTP :8000 /api/v1| API["api (FastAPI + Uvicorn)"]
  API -->|SQL / asyncpg| DB["db (pgvector/pgvector:pg17)"]
  MIG["migrate (one-shot Alembic)"] -->|upgrade head| DB
  WRK["worker (finance worker --health-server)"] -->|FOR UPDATE SKIP LOCKED| DB
```

| Service | Source / Image | Role | Port (Host -> Container) | Healthcheck |
|---|---|---|---|---|
| `db` | `pgvector/pgvector:pg17` | PostgreSQL 17 with `vector` extension (`postgres_data` volume) | `127.0.0.1:5432 -> 5432` | `pg_isready` |
| `migrate` | `./Financial/Dockerfile` | Runs `alembic upgrade head` once before `api` and `worker` start | None | Exits `0` on success |
| `api` | `./Financial/Dockerfile` | FastAPI backend API & Swagger docs (`/docs`) | `0.0.0.0:8000 -> 8000` | `GET /api/v1/health` |
| `worker` | `./Financial/Dockerfile` | Durable statement import & Gmail sync worker | Internal (`8001` health only) | `GET http://127.0.0.1:8001/health` |
| `frontend` | `./Finance_FE/Dockerfile` | Next.js App Router production server (`node server.js`) | `0.0.0.0:3000 -> 3000` | `GET /login` |

### Key Docker Files

- [`docker-compose.yml`](docker-compose.yml) — Orchestrates all five services and the `postgres_data` volume.
- [`docker/postgres/init.sql`](docker/postgres/init.sql) — Ensures `CREATE EXTENSION IF NOT EXISTS vector;` runs on initial DB creation.
- [`.env.example`](.env.example) — Root environment template read by Docker Compose.
- [`Financial/Dockerfile`](Financial/Dockerfile) & [`Financial/.dockerignore`](Financial/.dockerignore) — Multi-layer `uv` Python 3.13 image shared by `migrate`, `api`, and `worker`.
- [`Finance_FE/Dockerfile`](Finance_FE/Dockerfile) & [`Finance_FE/.dockerignore`](Finance_FE/.dockerignore) — Multi-stage Node 22 Alpine build using Next.js `output: "standalone"`.

---

## 2. Quick Start

### Prerequisites

- Docker Engine + Docker Compose v2 (`docker compose version`)

### Step 1 — Create `.env` from the template

From the workspace root (`d:\FDE_Training` or `/path/to/FDE_Training`):

```bash
cp .env.example .env
```

On Windows PowerShell:

```powershell
Copy-Item .env.example .env
```

### Step 2 — Generate required secrets and edit `.env`

Before starting the stack, **update these values in `.env`**:

1. **`POSTGRES_PASSWORD`**: Replace `replace-with-strong-db-password` with a strong password.
2. **`SECRET_KEY`**: Must be **at least 16 characters** and NOT `change-me-in-production` when `APP_ENV=production` (otherwise `api`, `worker`, and `migrate` will fail validation on startup). Generate one with:

   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(48))"
   ```

3. **`TOKEN_ENCRYPTION_KEY`** *(recommended)*: A Fernet key shared by `api` and `worker` so encrypted OAuth tokens remain readable across restarts and between services:

   ```bash
   python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

4. **Server / LAN URLs** *(if accessing from another computer — see [Section 4](#4-hosting-scenarios-localhost-lan-reverse-proxy))*:
   - `NEXT_PUBLIC_API_BASE_URL`
   - `FRONTEND_URL`
   - `CORS_ORIGINS`

### Step 3 — Build and start the stack

```bash
docker compose up -d --build
```

Docker Compose will:
1. Start `db` and wait until PostgreSQL is healthy.
2. Run `migrate` (`alembic upgrade head`) and wait for it to finish cleanly.
3. Start `api`, `worker`, and `frontend`.

### Step 4 — Verify everything is healthy

```bash
docker compose ps
```

Check endpoints from the server:
- Frontend UI: `http://localhost:3000`
- Backend Swagger UI: `http://localhost:8000/docs`
- Backend liveness: `http://localhost:8000/api/v1/health`
- Backend DB check: `http://localhost:8000/api/v1/health/db`

---

## 3. Complete `.env` Reference

All configuration for the Docker stack lives in the single root **`.env`** file (copied from [`.env.example`](.env.example)).

> [!IMPORTANT]
> **Two different `.env` files exist for local non-Docker development vs. Docker:**
> - **Docker Compose** uses the **root `.env`** (`./.env`). Both `Financial/.dockerignore` and `Finance_FE/.dockerignore` exclude subproject `.env*` files from container builds so local dev secrets are never baked into images.
> - **Non-Docker local dev** uses `Financial/.env` and `Finance_FE/.env.local`.

### 3.1 PostgreSQL & Compose Port Bindings

| Variable | Default | Description |
|---|---|---|
| `POSTGRES_USER` | `finsight` | PostgreSQL superuser created on first DB boot and used in `DATABASE_URL`. |
| `POSTGRES_PASSWORD` | *(must change)* | PostgreSQL password. Used by `db`, `migrate`, `api`, and `worker`. |
| `POSTGRES_DB` | `finance` | Database name created on first boot. |
| `POSTGRES_BIND_IP` | `127.0.0.1` | Host interface for Postgres port mapping. Kept at `127.0.0.1` so DB isn't exposed on LAN. |
| `POSTGRES_PORT` | `5432` | Host port mapped to Postgres `5432`. |
| `API_BIND_IP` | `0.0.0.0` | Host interface for the API container (`0.0.0.0` allows LAN access; use `127.0.0.1` behind a local reverse proxy). |
| `API_PORT` | `8000` | Host port mapped to API `8000`. |
| `FRONTEND_BIND_IP` | `0.0.0.0` | Host interface for the frontend container. |
| `FRONTEND_PORT` | `3000` | Host port mapped to frontend `3000`. |

> [!NOTE]
> `DATABASE_URL` is automatically injected by `docker-compose.yml` for `migrate`, `api`, and `worker` as:
> `postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@db:5432/${POSTGRES_DB}`
> You do **not** need to set `DATABASE_URL` in root `.env`. If you change `POSTGRES_USER`, `POSTGRES_PASSWORD`, or `POSTGRES_DB` **after** `postgres_data` was already initialized, update the role/password inside Postgres or recreate the volume (`docker compose down -v` — deletes data!).

### 3.2 Frontend Public Variables (`Finance_FE`)

| Variable | Default | Description |
|---|---|---|
| `NEXT_PUBLIC_API_BASE_URL` | `http://localhost:8000` | Browser-reachable base URL of the FastAPI backend (no trailing slash). |
| `NEXT_PUBLIC_API_V1_PREFIX` | `/api/v1` | API prefix appended to `NEXT_PUBLIC_API_BASE_URL`. Must match backend `API_V1_PREFIX`. |
| `NEXT_PUBLIC_APP_NAME` | `"FinSight AI"` | Display name shown in the frontend configuration. |

> [!WARNING]
> **Next.js bakes `NEXT_PUBLIC_*` variables into the JavaScript bundle at build time.**
> - Never put `http://api:8000` here — browsers run outside Docker and cannot resolve the internal `api` hostname.
> - Whenever you change any `NEXT_PUBLIC_*` variable in `.env`, you **must rebuild** the frontend image:
>   ```bash
>   docker compose up -d --build frontend
>   ```

### 3.3 Backend Core & Security (`Financial`)

Settings are validated by Pydantic in [`Financial/app/core/config.py`](Financial/app/core/config.py).

| Variable | Required / Default | Description |
|---|---|---|
| `APP_NAME` | `"Financial Tracker API"` | Service title shown in OpenAPI `/docs` and `/health`. |
| `APP_ENV` | `production` | One of `development`, `test`, `staging`, `production`. Enforces strong `SECRET_KEY` when `production`. |
| `DEBUG` | `false` | FastAPI debug flag. Keep `false` on servers. |
| `API_V1_PREFIX` | `/api/v1` | Versioned API route prefix. |
| `LOG_LEVEL` | `INFO` | One of `CRITICAL`, `ERROR`, `WARNING`, `INFO`, `DEBUG`. |
| `SECRET_KEY` | **Required** (>=16 chars in `production`) | Signs JWT access tokens and OAuth CSRF state tokens; fallback key for secret encryption. |
| `TOKEN_ENCRYPTION_KEY` | Recommended | Fernet key (or passphrase) used to encrypt stored OAuth tokens. Must match between `api` and `worker`. |
| `JWT_EXPIRE_MINUTES` | `10080` (7 days) | Access token lifetime in minutes. |
| `FRONTEND_URL` | `http://localhost:3000` | Allowed frontend redirect origin after OAuth completion. |
| `CORS_ORIGINS` | `["http://localhost:3000","http://127.0.0.1:3000"]` | **JSON array string** of allowed browser origins for CORS. |

### 3.4 Database Pool Tuning (`Financial`)

| Variable | Default | Description |
|---|---|---|
| `DB_ECHO` | `false` | Logs all SQL queries when `true`. Keep `false` in normal use. |
| `DB_POOL_SIZE` | `5` | SQLAlchemy async connection pool size per process (`api` and `worker` each keep a pool). |
| `DB_MAX_OVERFLOW` | `10` | Maximum overflow connections above `DB_POOL_SIZE`. |
| `DB_POOL_RECYCLE` | `300` | Seconds before recycling pooled DB connections. |

### 3.5 Gmail / Email Ingestion (Optional)

| Variable | Default | Description |
|---|---|---|
| `GMAIL_CLIENT_ID` | *(empty)* | Google OAuth 2.0 Client ID. Must be set together with `GMAIL_CLIENT_SECRET` (setting only one fails startup). |
| `GMAIL_CLIENT_SECRET` | *(empty)* | Google OAuth 2.0 Client Secret. |
| `GMAIL_REDIRECT_URI` | `http://localhost:8000/api/v1/integrations/gmail/callback` | Must match the browser-reachable backend callback URL and Google Cloud Console's authorized redirect URIs. |
| `GMAIL_SCOPES` | `https://www.googleapis.com/auth/gmail.readonly` | Read-only Gmail scope. |
| `GMAIL_INITIAL_SYNC_LOOKBACK_DAYS` | `365` | Lookback window (`1`–`3650`) for initial email backfill. |
| `RAW_RECORD_RETENTION_DAYS` | `365` | Retention window (`1`–`3650`) for raw ingested records. |

### 3.6 AI Assistant, Embeddings & Guardrails (Optional)

If omitted, core ledger, accounts, recurring rules, and manual CSV/PDF statement imports still work; AI synthesis and semantic embeddings degrade gracefully as documented in [`Financial/docs/DEVELOPMENT.md`](Financial/docs/DEVELOPMENT.md).

| Variable | Default | Description |
|---|---|---|
| `LLM_MODEL` | `openai/gpt-oss-120b` | Chat model identifier used by the Groq-compatible client. |
| `GROQ_API_KEY` | *(empty)* | Groq API key for assistant synthesis and optional categorization fallbacks. |
| `EMBEDDING_MODEL` | `gemini-embedding-001` | Gemini embedding model name. |
| `EMBEDDING_DIMENSIONS` | `1536` | Vector dimension (`1`–`4096`). Matches pgvector schema (`1536`). |
| `GEMINI_API_KEY` | *(empty)* | Google Gemini API key for document embeddings and semantic/hybrid search. |
| `AI_RATE_LIMIT_REQUESTS` | `30` | Max assistant requests per rate-limit window. |
| `AI_RATE_LIMIT_WINDOW_SECONDS` | `60` | Rate-limit window in seconds. |
| `AI_MAX_TOOL_CALLS_PER_RUN` | `12` | Tool call cap per assistant run (`1`–`50`). |
| `AI_REQUEST_TIMEOUT_SECONDS` | `45.0` | Timeout in seconds per assistant request. |

### 3.7 LangSmith Tracing (Optional)

| Variable | Default | Description |
|---|---|---|
| `LANGCHAIN_TRACING_V2` | `false` | Set `true` only if you want traces sent to LangSmith (traces can contain financial question text and evidence). |
| `LANGCHAIN_ENDPOINT` | `https://api.smith.langchain.com` | LangSmith API endpoint. |
| `LANGCHAIN_API_KEY` | *(empty)* | LangSmith API key. |
| `LANGCHAIN_PROJECT` | `finsight-local` | LangSmith project name. |

### 3.8 Locale Defaults

| Variable | Default | Description |
|---|---|---|
| `DEFAULT_TIMEZONE` | `Asia/Kolkata` | Valid IANA timezone (e.g., `UTC`, `Asia/Kolkata`, `America/New_York`). |
| `DEFAULT_CURRENCY` | `INR` | 3-letter uppercase ISO-4217 code (e.g., `INR`, `USD`, `EUR`). |

---

## 4. Hosting Scenarios (Localhost, LAN, Reverse Proxy)

### A. Same-machine local hosting (defaults)

Leave the URLs at their defaults:
- `NEXT_PUBLIC_API_BASE_URL=http://localhost:8000`
- `FRONTEND_URL=http://localhost:3000`
- `CORS_ORIGINS=["http://localhost:3000","http://127.0.0.1:3000"]`
- `GMAIL_REDIRECT_URI=http://localhost:8000/api/v1/integrations/gmail/callback`

### B. Local server on your LAN (e.g., server IP `192.168.1.50`)

Other devices on your network will open `http://192.168.1.50:3000`, so their browser needs to call `http://192.168.1.50:8000`:

```dotenv
NEXT_PUBLIC_API_BASE_URL=http://192.168.1.50:8000
FRONTEND_URL=http://192.168.1.50:3000
CORS_ORIGINS=["http://192.168.1.50:3000","http://localhost:3000"]
GMAIL_REDIRECT_URI=http://192.168.1.50:8000/api/v1/integrations/gmail/callback
```

Then rebuild the frontend so the new `NEXT_PUBLIC_API_BASE_URL` is bundled:

```bash
docker compose up -d --build
```

> [!NOTE]
> Google OAuth restricts non-HTTPS redirect URIs to `localhost` / `127.0.0.1`. If you use Gmail OAuth over LAN or a custom hostname, terminate HTTPS via a reverse proxy (Scenario C).

### C. Reverse Proxy with HTTPS (Caddy / Nginx / Traefik)

1. Bind Docker ports to loopback only so traffic goes through your reverse proxy:
   ```dotenv
   API_BIND_IP=127.0.0.1
   FRONTEND_BIND_IP=127.0.0.1
   ```
2. Point your proxy:
   - `https://finsight.example.com` -> `127.0.0.1:3000`
   - `https://api.finsight.example.com` -> `127.0.0.1:8000`
3. Update `.env` and rebuild `frontend`:
   ```dotenv
   NEXT_PUBLIC_API_BASE_URL=https://api.finsight.example.com
   FRONTEND_URL=https://finsight.example.com
   CORS_ORIGINS=["https://finsight.example.com"]
   GMAIL_REDIRECT_URI=https://api.finsight.example.com/api/v1/integrations/gmail/callback
   ```
   ```bash
   docker compose up -d --build
   ```

---

## 5. Day-2 Operations & Maintenance

### View logs

```bash
docker compose logs -f
docker compose logs -f api worker
```

### Update code and re-run migrations

```bash
git -C Financial pull
git -C Finance_FE pull
docker compose up -d --build
```

Because `migrate` runs `alembic upgrade head` before `api` and `worker` start, schema migrations apply automatically on `up`. You can also check or run migrations manually:

```bash
docker compose run --rm migrate alembic current
docker compose run --rm migrate alembic upgrade head
```

### Scale background workers

`worker` claims jobs safely with `FOR UPDATE SKIP LOCKED`, so you can run multiple workers:

```bash
docker compose up -d --scale worker=2
```

### Backup & restore PostgreSQL

**Backup:**

```bash
docker compose exec -T db pg_dump -U "${POSTGRES_USER:-finsight}" "${POSTGRES_DB:-finance}" > finsight_backup.sql
```

**Restore (into a fresh database):**

```bash
docker compose exec -T db psql -U "${POSTGRES_USER:-finsight}" -d "${POSTGRES_DB:-finance}" < finsight_backup.sql
```

### Stop or reset

```bash
docker compose down          # Stop containers, keep database volume
docker compose down -v       # Stop containers AND DELETE postgres_data volume
```

---

## 6. Troubleshooting

| Symptom | Likely Cause & Fix |
|---|---|
| `api` / `migrate` / `worker` exits immediately with `SECRET_KEY must be at least 16 characters...` | `APP_ENV=production` is set while `SECRET_KEY` is still a placeholder or shorter than 16 chars. Generate a strong `SECRET_KEY` in `.env` and restart. |
| Frontend loads, but API calls go to `localhost:8000` from another LAN machine | `NEXT_PUBLIC_API_BASE_URL` is baked at build time. Update `.env` with your server's LAN IP/domain and run `docker compose up -d --build frontend`. |
| Browser console reports CORS error | Ensure the exact browser URL (scheme + host + port) is included in `CORS_ORIGINS` as a JSON array, e.g. `["http://192.168.1.50:3000"]`, then run `docker compose up -d api`. |
| `ValueError: GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET must be set together` | Either set both `GMAIL_CLIENT_ID` and `GMAIL_CLIENT_SECRET`, or leave both empty. |
| Statement imports or Gmail syncs stay `pending` | Check `docker compose ps` and `docker compose logs worker` to ensure `worker` is running and healthy. |
| `Invalid or corrupted encrypted token` after restarting `api` or `worker` | Ensure `TOKEN_ENCRYPTION_KEY` (and `SECRET_KEY`) are set to stable values in `.env` so both `api` and `worker` share the exact same key. |
