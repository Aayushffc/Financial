# AI Agent, MCP, Evaluation & Security Architecture (Phase 5 Batches 4–9)

Batches 4 through 9 turn FinSight AI into a tool-using, conversational, MCP-compatible, evaluated, and hardened personal finance assistant.

---

## Multi-Layer Agent & Guardrail Flow

```mermaid
flowchart TB
    REQ["User Question (/assistant/ask or /assistant/chat)"] --> SECIN["Batch 9: SlidingWindowRateLimiter + Prompt Injection Guard"]
    SECIN --> CLARIFY{"Unresolved Follow-up & No History?"}
    CLARIFY -->|Yes| ASKBACK["Return needs_clarification=true + Clarifying Questions"]
    CLARIFY -->|No| HIST["Batch 6: Load Recent Persisted Turns + Context Summary"]
    HIST --> TIMEOUT["asyncio.wait_for (45s Timeout Budget)"]

    subgraph LangGraph["Batch 5: Compiled LangGraph StateGraph"]
        PLAN["planner_node (Groq Chat Completions + Tool Schemas)"]
        PLAN -->|pending_tool_calls within max_steps| EXEC["execute_tools_node (Max AI_MAX_TOOL_CALLS_PER_RUN=12)"]
        EXEC -->|Tool JSON + Error Recovery| PLAN
        PLAN -->|Answer ready or budget reached| FIN["finalize_node (Deduplicate Sources & Citations)"]
    end

    EXEC --> REG["Batch 4: FinancialToolRegistry (9 Read-Only User-Scoped Tools)"]
    REG --> SQL["PostgreSQL Structured Ledger Tools (8)"]
    REG --> RAG["Document RAG Tool (search_financial_documents)"]

    TIMEOUT --> LangGraph
    FIN --> REDACT["Batch 9: Output Redaction (PAN/CVV/Keys) + Metrics + Logging"]
    REDACT --> PERSIST["Persist AssistantMessage + Updated Context Summary"]
```

---

## Batch 4 — Financial AI Tool Layer (`app/modules/ai_tools/`)
Defined in [registry.py](file:///d:/FDE_Training/Financial/app/modules/ai_tools/registry.py) and [schemas.py](file:///d:/FDE_Training/Financial/app/modules/ai_tools/schemas.py):
- **SQL Ledger Tools**:
  1. `get_account_balances` — liquid vs credit card balances & net position.
  2. `get_credit_cards_summary` — card limits, utilization %, billing cycle spend, and due dates.
  3. `get_spending_summary` — PostgreSQL `SUM`/`COUNT` excluding `transfer` and `card_payment`, with friendly category synonym mapping (`"food"` -> `"Food and dining"`) and multi-currency warnings.
  4. `compare_spending_periods` — compares two windows (defaults to last calendar month vs prior month) with absolute delta, percentage change, and `spent_more`/`spent_less` flags.
  5. `search_transactions` — bounded (`limit <= 50`) canonical transaction search.
  6. `get_recurring_and_upcoming` — active subscriptions/rent/salary/EMIs + upcoming cashflow forecast.
  7. `get_reconciliation_and_review_status` — statement reconciliation & uncertain match review queue.
  8. `list_merchants_summary` — normalized merchants and aliases.
- **Document RAG Tool**:
  9. `search_financial_documents` — hybrid RAG evidence & `[C1..Cn]` citations (`generate_answer=false` inside tool calls so LangGraph synthesizes once cleanly).
- **Security Guarantee**: Every tool is strictly read-only, validates args with Pydantic, rejects any caller-supplied `user_id`, and executes strictly inside the authenticated `(user, session)` context.

---

## Batch 5 & Batch 6 — LangGraph Orchestration & Conversational Memory
- **StateGraph ([graph.py](file:///d:/FDE_Training/Financial/app/modules/agent/graph.py))**: Compiles `START -> planner -> execute_tools -> planner -> finalize -> END`. When `step_count == max_steps`, `planner_node` disables tool calls (`tools=None`) so the agent always produces a grounded synthesis from already retrieved data.
- **Persistent Multi-Turn Chat ([conversation_service.py](file:///d:/FDE_Training/Financial/app/modules/agent/conversation_service.py))**:
  - Stores `AssistantConversation` (with `context_summary` working memory) and `AssistantMessage` rows scoped by composite FK `(conversation_id, user_id)`.
  - Automatically injects recent chronological turns (`history_limit=10`) so follow-ups like `"What about groceries?"` resolve seamlessly, while short pronoun follow-ups with empty history trigger clarification questions immediately without guessing.

---

## Batch 7 — Model Context Protocol (MCP) Server (`app/modules/mcp/`)
- Built with `mcp.server.mcpserver.MCPServer` (`mcp==2.3.0`) in [server.py](file:///d:/FDE_Training/Financial/app/modules/mcp/server.py):
  - **9 Read-Only MCP Tools**: Exact equivalents of Batch 4 tools annotated with `ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)`, each running inside its own isolated `AsyncSession` scoped to an active verified user.
  - **2 MCP Resources**: `finsight://catalog/tools` and `finsight://ledger/balances`.
  - **2 MCP Prompts**: `monthly_spending_review` and `statement_fee_audit`.
  - **Transports**: Standalone `stdio` or `streamable-http` via `python -m app.modules.mcp` ([__main__.py](file:///d:/FDE_Training/Financial/app/modules/mcp/__main__.py)), plus REST discovery via `GET /api/v1/mcp/manifest`.

---

## Batch 8 — Evaluation & Reliability (`app/modules/evaluation/`)
- [service.py](file:///d:/FDE_Training/Financial/app/modules/evaluation/service.py) measures:
  - **RAG Evaluation (`POST /evaluation/run-rag`)**: `Recall@K`, Mean Reciprocal Rank (`MRR`), and top-hit `section_accuracy`.
  - **Agent Evaluation (`POST /evaluation/run-agent`)**: `pass_rate`, `tool_selection_precision`, `tool_selection_recall`, `intent_match`, `grounding_match`, `clarification_match`, `phrase_coverage`, and `latency_ms` across a curated 6-case benchmark suite (`GET /evaluation/benchmark-cases`).

---

## Batch 9 — Security, Observability & Hardening (`app/core/ai_security.py`)
- **Prompt Injection Defense**: `assert_safe_ai_input` rejects instruction overrides, system-prompt exfiltration, credential dumps, and SQL/cross-tenant bypass probes (`HTTP 422`).
- **Sensitive Output Redaction**: `redact_sensitive_financial_text` masks 13–19 digit card PANs, CVVs, Bearer tokens, and API keys across document indexing, RAG answers, and LangGraph outputs.
- **Rate Limits & Budgets**: `SlidingWindowRateLimiter` (`AI_RATE_LIMIT_REQUESTS=30` / `60s` -> `HTTP 429`), per-run tool cap (`AI_MAX_TOOL_CALLS_PER_RUN=12`), and request timeout (`AI_REQUEST_TIMEOUT_SECONDS=45.0`).
- **Observability**: Logs safe run summaries to `app.ai` and exposes live counters at `GET /api/v1/assistant/metrics`.
