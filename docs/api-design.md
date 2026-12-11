# API design and implementation guide

FinSight exposes versioned JSON routes at `/api/v1`. FastAPI generates OpenAPI and Swagger UI from the route declarations and Pydantic schemas; that generated contract is the final authority for exact fields, enums, constraints, and status codes.

## Request path

```mermaid
sequenceDiagram
  participant C as Client
  participant R as FastAPI route
  participant A as Auth/dependencies
  participant S as Domain service
  participant Repo as Repository
  participant DB as PostgreSQL
  C->>R: HTTP request + Bearer JWT
  R->>A: Resolve CurrentUser and session
  A-->>R: user + AsyncSession
  R->>S: validated schema + authenticated user
  S->>Repo: user-scoped query/update
  Repo->>DB: SQLAlchemy statement
  DB-->>Repo: result
  Repo-->>S: model(s)
  S-->>R: response schema
  R-->>C: JSON + HTTP status
```

## Conventions

- Route handlers in `app/api/v1/endpoints/` define HTTP concerns and should delegate workflow logic to services.
- Dependencies in `app/api/dependencies.py` provide the authenticated `CurrentUser`, async SQLAlchemy session, and service construction.
- Request and response contracts use Pydantic schemas. Constrain amounts, IDs, dates, string lengths, enum values, and nested inputs at the boundary.
- `GET` reads; `POST` creates or invokes a domain action; `PATCH` changes mutable fields; `DELETE` removes/archives according to that resource's semantics.
- Create operations usually return `201`. Durable queue operations return `202 Accepted` plus a job identifier. `204` is used for no-body deletes where defined.
- Tenant-owned resource queries must include authenticated user scope in repositories/services. Never authorize based only on the path ID.
- Cross-user IDs should not reveal whether another user's record exists. Use the application's not-found behavior.
- Database writes should commit at the service/workflow boundary after related records are consistent. A service invoked by the worker uses the same ownership and transaction rules as a route.
- Return structured application errors (`AppError` subclasses) for expected failures. Unexpected errors are logged by exception middleware with request context; do not include secrets in details.
- Monetary fields use `Decimal`, not float. Currency and date/time meanings belong in explicit fields; SQL aggregation should separate currencies.

## Asynchronous work

Long imports/backfills create `IngestionJob` rows. Request payloads/results are stored in job data, the worker claims jobs transactionally, and the client polls a user-scoped status route. `202` means accepted, not finished. Job code must be retry-aware/idempotent; use source hashes/references and checkpoint state as appropriate.

## AI tool API

`FinancialToolRegistry` owns read-only tool definitions and typed argument schemas. Each handler receives the authenticated user and a database session and returns a structured `ToolInvocationResult`. It must not use a model-authored `user_id` or raw SQL. Graph-only mutations such as `record_transaction` are explicit separate handlers and are not exposed by the read-only registry/MCP.

## Frontend/API alignment

The TypeScript contract is in `Finance_FE/src/types/api.ts`; calls are wrapped in `Finance_FE/src/lib/api.ts` and statement job calls in `statementImportApi.ts`. When modifying an endpoint, update all of:

1. Pydantic request/response schemas.
2. Route and service behavior.
3. Frontend types and client wrappers, when used by the UI.
4. OpenAPI-derived/API reference docs and relevant workflow docs.
5. Automated checks/tests when requested by the change workflow.

Use `http://127.0.0.1:8000/docs` to inspect the live generated schema. See [HTTP API reference](API_REFERENCE.md) for endpoint groups.
