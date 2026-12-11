# System architecture

FinSight runs as a web client, API, shared PostgreSQL database, and a separate durable-job worker. External providers (Google Gmail, Groq-compatible chat, Gemini embeddings, optional LangSmith) are adapters behind service boundaries.

## Runtime topology

```mermaid
flowchart TB
  Browser[Next.js browser app] -->|HTTPS JSON + Bearer JWT| API[FastAPI API]
  API --> Services[Domain services]
  Services --> Repos[SQLAlchemy repositories]
  Repos --> DB[(PostgreSQL / pgvector)]
  API -->|queue jobs| DB
  Worker[Finance worker process] -->|claim with row locks| DB
  Worker --> Services
  Services --> Gmail[Google Gmail API]
  Services --> LLM[Groq-compatible chat API]
  Services --> Embed[Gemini embedding API]
  API -. optional traces .-> LangSmith[LangSmith]
```

## Backend boundaries

- `app/api/` defines HTTP routes, auth dependencies, request/response models, and status handling.
- `app/schemas/` defines Pydantic contracts and input validation.
- `app/services/` owns workflow/business rules. It coordinates multiple repositories and can call infrastructure clients.
- `app/repositories/` owns SQLAlchemy queries and persistence.
- `app/models/` describes ORM tables, relationships, indexes, constraints, and enums.
- `app/infra/` wraps external APIs (Gmail, Groq-compatible LLM, Gemini embeddings).
- `app/modules/` groups AI tools, the LangGraph agent, RAG, MCP, and evaluation.
- `alembic/versions/` is the PostgreSQL schema history.

Routes should stay thin: authenticate/validate, call a service, serialize a schema. Services should enforce ownership and business invariants even when called from workers or assistant tools. Repositories should receive user scope for tenant data rather than relying on client-supplied filters alone.

## Main data paths

1. **Interactive ledger:** browser → auth-scoped API → domain service → repository → PostgreSQL.
2. **Gmail ingestion:** Gmail OAuth/sync → durable job and raw email evidence → classification/extraction → review/promotion or matching → canonical ledger source.
3. **Statement import:** browser queue → PostgreSQL job → worker parse/preview → browser review → commit job → statement, transaction/source/match, account snapshot, optional RAG text.
4. **AI question:** authenticated API → guardrails/conversation context → LangGraph planner → user-scoped SQL/RAG tool(s) → synthesis/citations → safe response/persistence.
5. **Document question:** extract/sanitize text → chunks/optional embeddings → user-scoped keyword/vector retrieval → fusion/reranking → cited answer.

## Data and trust boundaries

- The database is the source for structured balances and transactions. A document chunk is evidence about a document, not a replacement for SQL.
- The authenticated API user is the tenant identity. AI tool JSON cannot override it. LangGraph Studio is a local development facility that resolves a configured user email; it is not production auth.
- Gmail tokens are encrypted. Uploaded/Gmail attachment bytes are processed in memory in the documented flows and are not persisted as local files.
- The worker and API coordinate through database rows. They should run the same application version and database URL. Multiple worker instances coordinate claims with `SKIP LOCKED`.
- External AI calls are optional integrations, never a direct database authority. Protect financial question/evidence data when enabling remote traces.

## Process lifecycle

`app.main` creates the FastAPI application and disposes the SQLAlchemy engine on shutdown. `uv run dev` starts auto-reload API development. `uv run finance worker` starts the separate poll loop. Deployment uses separate API/worker services. The API does not automatically start the durable worker; a queued job remains pending when no worker claims it.

## Related architecture guides

- [Ledger and transaction intelligence](ARCHITECTURE_LEDGER_AND_TRANSACTION_INTELLIGENCE.md)
- [Gmail ingestion](ARCHITECTURE_EMAIL_INGESTION.md)
- [Statements](STATEMENT_IMPORT_GUIDE.md)
- [RAG](ARCHITECTURE_RAG_AND_DOCUMENT_INTELLIGENCE.md)
- [AI and LangGraph](ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md)
