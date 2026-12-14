# FinSight backend documentation

This documentation is organized around the current implementation in `Financial/app`, the ORM models, and Alembic migrations. For local work start with the development guide; for product behavior start with features and workflows. FastAPI's generated OpenAPI at `/docs` is the authoritative request/response contract.

## Start here

| Document | Use it to understand |
|---|---|
| [Project overview](PROJECT_OVERVIEW.md) | Concise explanation of backend responsibilities, data flow, and core domain boundaries |
| [Development guide](DEVELOPMENT.md) | Install/configure the API, database/migrations, worker, LangGraph Studio, and operational checks |
| [Features and workflows](FEATURES_AND_WORKFLOWS.md) | Every main product area, source-of-truth rules, AI boundaries, external services |
| [Domain model](domain-model.md) | Current ORM entities, relationships, tenant constraints, and ledger semantics |
| [HTTP API reference](API_REFERENCE.md) | Route inventory, authentication expectations, status behavior, and OpenAPI link |
| [End-to-end workflow guide](END_TO_END_JOURNEY_AND_API_TESTING.md) | A practical walkthrough from account setup to statements, documents, and assistant |

## Architecture references

| Document | Focus |
|---|---|
| [Ledger and transaction intelligence](ARCHITECTURE_LEDGER_AND_TRANSACTION_INTELLIGENCE.md) | Balances, transaction sources, merchants, categories, matching, transfers, recurring rules |
| [Statement import](STATEMENT_IMPORT_GUIDE.md) | CSV/PDF parsing, worker jobs, preview, commit, reconciliation, and statement authority |
| [Gmail ingestion](ARCHITECTURE_EMAIL_INGESTION.md) | OAuth, sync modes, classification, extraction, jobs, attachments, and retention |
| [Gmail persistence model](gmail-ingestion.md) | Email tables, ownership constraints, idempotency, and lifecycle state |
| [Document intelligence and RAG](ARCHITECTURE_RAG_AND_DOCUMENT_INTELLIGENCE.md) | Safe document ingestion, chunking, embeddings, search, citations, and limits |
| [Assistant, LangGraph, MCP, and evaluation](ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md) | Graph state/nodes, tools, persistent chat, Studio, MCP, benchmarks, and guardrails |
| [API design](api-design.md) | Route/service/schema/repository boundaries and API conventions |
| [System architecture](architecture.md) | Runtime processes, data flow, dependency boundaries, and deployment shape |

## Design summary

```mermaid
flowchart LR
  FE[Next.js frontend] --> API[FastAPI /api/v1]
  API --> SVC[Domain services]
  SVC --> REPO[Repositories]
  REPO --> DB[(PostgreSQL + pgvector)]
  GMAIL[Gmail read-only OAuth] --> JOB[Durable ingestion jobs]
  PDF[CSV/PDF upload] --> JOB
  WORKER[Separate worker process] --> JOB
  WORKER --> SVC
  SVC --> LEDGER[Canonical ledger and evidence]
  LEDGER --> SQLTOOLS[SQL assistant tools]
  DB --> RAG[Document retrieval]
  SQLTOOLS --> GRAPH[LangGraph assistant]
  RAG --> GRAPH
  GRAPH --> FE
```

`FinancialAccount`, `Transaction`, and `TransactionSource` form the central financial data path. SQL is used for exact financial calculations; RAG is used for unstructured wording and evidence citations. The worker is a separate process for durable ingestion/import work and must share the API's database and code version.

## Frontend documentation

The frontend has a separate codebase and documentation: [user guide](../../Finance_FE/docs/USER_GUIDE.md) and [frontend architecture](../../Finance_FE/docs/FRONTEND_ARCHITECTURE.md). The frontend README links to local setup/deployment.

## Keeping documentation accurate

When changing a workflow, update the feature guide and the focused architecture page; when changing data fields, update the model guide; when changing routes/schemas, update the API reference. Document observed behavior and known external dependencies instead of planned behavior. Do not commit personal `.env` values, tokens, real financial data, raw imported attachments, or tracing payloads into docs.
