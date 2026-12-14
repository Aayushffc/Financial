# Backend project overview

The FinSight backend is the trusted service behind the web application. It authenticates users, stores financial records in PostgreSQL, applies ledger and account rules, imports statement/email evidence, and serves the data used by the frontend and AI assistant.

## Responsibilities

- **API:** FastAPI routes accept and validate requests, authenticate the current user, and return typed responses.
- **Domain services:** Business workflows such as transaction matching, statement import, Gmail sync, recurring forecasts, document retrieval, and assistant execution.
- **Persistence:** SQLAlchemy models and repositories operate on PostgreSQL. Alembic migrations evolve the deployed schema.
- **Worker:** A separate process claims durable jobs from PostgreSQL and executes statement and Gmail work. The API and worker must share a database and compatible code/configuration.
- **AI and document search:** LangGraph coordinates user-scoped finance tools. SQL supports exact financial calculations; RAG retrieves text passages and citations from indexed documents.

## Core data path

`Transaction` is the canonical ledger row. `TransactionSource` records evidence such as manual entry, assistant capture, email, or a statement. `TransactionMatch` links related records for review and reconciliation. Statements can update an existing matched transaction with authoritative date and amount details. Documents provide searchable wording and evidence but are not used as a substitute for ledger totals.

```text
Frontend → FastAPI → domain services → repositories → PostgreSQL
                                  ↑                    ↑
                                  └──── worker jobs ───┘
```

All financial operations must remain scoped to the authenticated user. Account balances, transaction direction/kind, transfers, card settlements, and currency behavior are enforced by backend services rather than trusted to the browser.

## Read next

- [Backend README](../README.md) — setup, commands, configuration, and deployment.
- [Backend docs hub](README.md) — index of product workflows and architecture.
- [Features and workflows](FEATURES_AND_WORKFLOWS.md) — current user-visible behavior and source-of-truth rules.
- [Domain model](domain-model.md) — entities and relationships.
- [System architecture](architecture.md) — runtime structure and dependencies.
- [API reference](API_REFERENCE.md) — route inventory.
- [Statement import](STATEMENT_IMPORT_GUIDE.md) — preview, worker commit, reconciliation, and troubleshooting.
- [Gmail ingestion](ARCHITECTURE_EMAIL_INGESTION.md) — OAuth, sync, extraction, and retention.
- [AI/LangGraph/MCP](ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md) — graph workflow, tools, safety, and evaluation.

The [repository root README](../../README.md) describes the product for nontechnical readers. The [frontend README](../../Finance_FE/README.md) and [frontend docs](../../Finance_FE/docs/README.md) cover the browser application.
