# AI assistant, LangGraph, MCP, and evaluation

The assistant combines a language model for intent and wording with server-owned tools for facts. SQL tools query the authenticated user's structured ledger; document search retrieves that user's indexed evidence. The model does not receive a database connection and cannot choose a tenant ID.

## Request paths

```mermaid
flowchart LR
  UI[Assistant chat UI] --> CHAT[POST /assistant/chat]
  API[POST /assistant/ask] --> SVC[FinancialAgentService]
  CHAT --> CONV[ConversationService: load history and save turn]
  CONV --> SVC
  SVC --> GUARD[Input safety, clarification, rate limit, timeout]
  GUARD --> GRAPH[LangGraph StateGraph]
  GRAPH --> PLAN[planner]
  PLAN -->|tool calls| EXEC[execute_tools]
  EXEC --> REG[FinancialToolRegistry]
  REG --> SQL[User-scoped SQL services]
  REG --> RAG[Financial document RAG]
  EXEC --> PLAN
  PLAN -->|answer or budget reached| FINAL[finalize citations and sources]
  FINAL --> SAFE[Redact sensitive output and record metrics]
  SAFE --> CHAT
  SAFE --> API
```

`POST /assistant/ask` is a one-shot question. `POST /assistant/chat` wraps the same agent with a persisted conversation. The graph and services are in [`app/modules/agent/`](../app/modules/agent/); tool schemas and handlers are in [`app/modules/ai_tools/`](../app/modules/ai_tools/).

## Graph state and nodes

`AgentGraphState` carries the question, model messages, tool-step budget, pending calls, trace, unique tool names, sources, citations, warnings, final answer, and token counts.

The compiled graph is:

```mermaid
flowchart TD
  START --> INIT[initialize - Studio graph only]
  INIT --> PLAN[planner]
  PLAN -->|valid tool calls within step budget| EXEC[execute_tools]
  EXEC --> PLAN
  PLAN -->|no tool call or budget reached| FINAL[finalize]
  FINAL --> END
  START -->|API graph has user/session already bound| PLAN
```

- **Initialize:** Studio graph only. Reads `context.user_email`, finds an active user, and creates an initial prompt/state. This email context is for local development and is not a substitute for API authentication.
- **Planner:** Starts with a small deterministic router for common unambiguous questions (period comparison, balances/liabilities, card utilization/due date, recurring items, and statement fees). This avoids unnecessary model planning for these patterns. Other questions use Groq-compatible chat completion with registered function schemas.
- **Tool execution:** Validates JSON arguments, rejects unknown tools and caller-supplied `user_id`, invokes each registered handler using an already-bound user/session, accumulates tool output/citations/warnings, and returns control to the planner. A separate `record_transaction` write tool is handled explicitly by the graph and `TransactionService`.
- **Finalization:** Adds human-readable source references for citations. The response serializer determines intent from tool traces (`sql_ledger`, `document_rag`, `hybrid`, or `general`), computes a coarse confidence, extracts clarification markers, redacts sensitive values, and can omit the detailed trace unless requested.

When the step budget is reached, the planner is asked to synthesize only from evidence already returned and receives no tool schemas. If final model synthesis fails after a successful tool result, a verified JSON payload can be returned with a warning. Failed tools are recorded in the trace and are not presented as successful evidence.

## Tool catalog

The registry exposes nine read-only tools. `record_transaction` is an additional write operation available to the graph, not part of the read-only registry or MCP manifest.

| Tool | Source | Purpose |
|---|---|---|
| `get_account_balances` | SQL | Liquid account balances, card liabilities, available credit, and net position |
| `get_credit_cards_summary` | SQL | Credit limits, utilization, billing window, cycle activity, and next due date |
| `get_spending_summary` | SQL | Gross/net spending and income, grouped by currency/category/merchant; excludes transfers/card payments |
| `compare_spending_periods` | SQL | Compare two periods; defaults to the last full month and the month before |
| `search_transactions` | SQL | Bounded user-scoped transaction search |
| `get_recurring_and_upcoming` | SQL | Recurring rules and forecast for a day horizon |
| `get_reconciliation_and_review_status` | SQL | Statement reconciliation and uncertain match status |
| `list_merchants_summary` | SQL | Merchant names, aliases, and category mappings |
| `search_financial_documents` | RAG | Search statement/receipt/notice text and return evidence citations |

All SQL tools call existing domain services/repositories rather than constructing model-authored SQL. The document tool asks RAG for evidence without asking it to generate a second answer; the LangGraph finalizer owns answer synthesis.

### Recording a transaction

If the user explicitly asks the assistant to record an expense/income/refund/payment, the model may call `record_transaction`. The graph validates amount, description, direction, kind, category, payment method, date, currency, and account hint. Account resolution must find a suitable active account; ambiguous choices raise a user-facing error instead of guessing. `TransactionService` creates the ledger row and an assistant-specific `manual_nl` source. The transaction service applies its account-balance update rules. Statement import can later identify this source type and reconcile/remove an absent assistant entry within a complete statement period.

## Multi-turn conversations

`ConversationService.chat` loads recent user/assistant messages for the conversation (up to the configured history limit), passes them with `context_summary` into the same graph, and persists the user and assistant messages, sources, citations, warnings, trace, grounding/confidence, clarification result, and token usage. The compact context summary tracks turn count and the last question/intent/tools; it supplements rather than replaces the actual recent turns.

Conversation titles are derived from the first real prompt; titles are not intended to remain a generic placeholder. Archiving hides a conversation from the normal active list while preserving its history. All conversation lookups are tenant-scoped.

If a short follow-up has no useful conversation history (for example “What about groceries?” as a new chat), the clarification detector can ask what period or calculation is intended. In a persisted conversation, prior turns can resolve the follow-up.

## LangGraph Studio development

`langgraph.json` maps graph ID `financial_assistant` to `app.modules.agent.dev_graph:graph`. The development graph uses the same builder but includes the `initialize` node. Start the API/database and run `uv run langgraph dev`; on each graph run provide `context.user_email` for an active local user.

Studio is not the FastAPI runtime. The API builds a graph with the authenticated user and request session already bound, so API requests do not show inside the local Studio server. Remote LangSmith tracing is a separate optional integration and may contain user questions and financial evidence.

## MCP

The MCP server in `app/modules/mcp/server.py` adapts the nine read-only registry tools. It also publishes the tool catalog and account-balance resource, plus prompts for a monthly review and statement-fee audit. The REST endpoint `/api/v1/mcp/manifest` documents available capabilities. The standalone server supports stdio and streamable HTTP transports; see [MCP and evaluation runbook](DEVELOPMENT.md#langgraph-studio).

MCP does not expose `record_transaction`; its tool annotations indicate read-only operations. A user email supplied to the standalone MCP server selects an existing active user and must be protected as carefully as an access token.

## Evaluation and observability

`GET /evaluation/benchmark-cases` returns the curated six-case SQL/RAG/clarification set. `POST /evaluation/run-agent` runs it and reports pass rate, expected/actual tool selection, tool-selection precision/recall, intent and grounding/clarification matches, phrase coverage, and latency. `POST /evaluation/run-rag` evaluates retrieval against curated evidence cases using recall/ranking/section measures. `GET /assistant/metrics` returns in-process counters for agent runs, latency, tool calls/failures, prompt-injection blocks, rate limiting, and token use.

A benchmark pass is not a guarantee for arbitrary wording or for data the user has not imported. When investigating a failed case, inspect its actual trace and distinguish: no selected tool, tool error, empty underlying data, wrong scope/filter, missing document index, insufficient retrieved evidence, or synthesis mismatch. “General / no tools” is appropriate only when no financial evidence is needed; a financial fact question without its expected tool is a routing failure.

## Security controls

- Input guard checks likely instruction override, credential exfiltration, or tenant/SQL bypass probes.
- A sliding-window rate limiter and request timeout bound API agent work; the per-run tool-call cap is separately configured.
- Tool arguments are Pydantic-validated; `user_id` is rejected from tool arguments. Authenticated identity is bound server-side.
- SQL and RAG queries apply user scope at repository/service boundaries.
- Sensitive values are redacted from assistant output. OAuth secrets are encrypted at rest; API logs should not include raw credentials/passwords.
- AI output is not itself authoritative. Use transaction/statement records for financial facts and citations for document claims.

Settings are documented in [Development](DEVELOPMENT.md#external-services-and-expected-degradation) and defined in [`config.py`](../app/core/config.py). Routes are listed in the [API reference](API_REFERENCE.md).
