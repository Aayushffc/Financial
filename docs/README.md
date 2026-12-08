# FinSight AI — Documentation Hub

Welcome to the complete technical and API validation documentation for **FinSight AI** (`d:\FDE_Training\Financial`). Every document in this folder is verified directly against the implemented codebase, database migrations (Alembic head `3bd4f8b6a968`), and automated test suite.

---

## High-Level System Architecture

```mermaid
flowchart TB
    subgraph Channels["1. External Channels & User Input"]
        GMAIL["Gmail API (OAuth2 + Emails + PDF Attachments)"]
        API["FastAPI REST API (/api/v1)"]
        MCPCLIENT["MCP Clients (Claude Desktop / Cursor / Antigravity)"]
    end

    subgraph Ingestion["2. Ingestion & Document Intelligence"]
        OAUTH["IntegrationService (Fernet OAuth Tokens)"]
        SYNC["EmailSyncService + Classification + Extraction"]
        DOCINT["DocumentIntelligenceService (In-Memory PDF + OTP Filter + Masking)"]
    end

    subgraph Storage["3. Neon PostgreSQL + pgvector"]
        LEDGER["Canonical Ledger (Accounts, Cards, Transactions, Transfers, Statements, Matches, Recurring)"]
        MERCH["Merchant Catalog (Merchants + Aliases)"]
        VEC["RAG Store (FinancialDocument + DocumentChunk VECTOR 1536 + GIN FTS)"]
        CONV["Conversational Store (AssistantConversation + AssistantMessage)"]
    end

    subgraph AI["4. AI Agent, Tools, Evaluation & Guardrails"]
        RAG["FinancialRagService (Hybrid RRF + Reranker + Citations)"]
        TOOLS["FinancialToolRegistry (9 Read-Only SQL + RAG Tools)"]
        AGENT["LangGraph StateGraph (Planner -> Tools -> Finalizer)"]
        MCPSRV["MCPServer (Tools + Resources + Prompts)"]
        SEC["AI Security & Observability (Injection Guard, Redaction, Rate Limiter, Metrics)"]
        EVAL["EvaluationService (RAG Recall/MRR + Agent Benchmark Suite)"]
    end

    GMAIL --> OAUTH --> SYNC
    SYNC --> LEDGER
    SYNC --> DOCINT
    API --> LEDGER
    API --> DOCINT --> VEC
    VEC --> RAG
    LEDGER --> TOOLS
    RAG --> TOOLS
    TOOLS --> AGENT
    AGENT <--> CONV
    TOOLS --> MCPSRV --> MCPCLIENT
    SEC -. protects .-> AGENT
    SEC -. protects .-> TOOLS
    SEC -. protects .-> RAG
    EVAL --> AGENT
    EVAL --> RAG
```

---

## Documentation Map

| Guide | What It Covers | Best Used For |
|---|---|---|
| **[END_TO_END_JOURNEY_AND_API_TESTING.md](END_TO_END_JOURNEY_AND_API_TESTING.md)** | Complete 7-stage manual & API validation playbook with Mermaid sequence graphs, PowerShell/`curl` requests, expected outcomes, and multi-user boundary checks | **Start here before building the UI** |
| **[API_REFERENCE.md](API_REFERENCE.md)** | Every active HTTP endpoint under `/api/v1` grouped by domain, method, role, request fields, and response shapes | API integration & Swagger cross-checks |
| **[ARCHITECTURE_EMAIL_INGESTION.md](ARCHITECTURE_EMAIL_INGESTION.md)** | Gmail OAuth, `EmailSync` cursors, `IngestionJob` retries, classification, extraction, and in-memory attachment verification | Debugging Gmail sync & email extraction |
| **[ARCHITECTURE_LEDGER_AND_TRANSACTION_INTELLIGENCE.md](ARCHITECTURE_LEDGER_AND_TRANSACTION_INTELLIGENCE.md)** | Accounts, credit card cycles, multi-source provenance, transfers, plus Phase 4 normalization, merchants, categorization, matching, and recurring detection | Understanding ledger math & reconciliation |
| **[ARCHITECTURE_RAG_AND_DOCUMENT_INTELLIGENCE.md](ARCHITECTURE_RAG_AND_DOCUMENT_INTELLIGENCE.md)** | OTP skipping, PAN/CVV masking, in-memory PDF parsing, section chunking, Gemini `pgvector`, FTS RRF, reranking, and `[C#]` citations | Document Q&A & retrieval tuning |
| **[ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md](ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md)** | Batch 4 SQL/RAG tools, Batch 5 LangGraph workflow, Batch 6 multi-turn conversations & clarifications, Batch 7 MCP server, Batch 8 evaluation, and Batch 9 security | Agent orchestration, MCP, evals & hardening |
