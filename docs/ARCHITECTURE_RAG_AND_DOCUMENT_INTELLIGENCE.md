# RAG & Financial Document Intelligence Architecture (Phase 5 Batches 1–3)

FinSight AI deliberately separates **structured ledger data** (queried via SQL) from **unstructured financial documents** (bank/card statements, fee schedules, receipts, invoices, bank notices queried via RAG).

---

## What Gets Embedded vs Queried via SQL

| Data Type | Storage & Retrieval | Why |
|---|---|---|
| Individual transactions, balances, card utilization, category sums, recurring bills | **PostgreSQL SQL Ledger** | Exact arithmetic, multi-currency precision, zero approximation |
| Bank statements, card statement terms, fee notices, receipts, invoices, financial emails | **PostgreSQL + `pgvector` Hybrid RAG** | Unstructured explanations, clauses, fee rules, and page/section Q&A |
| Login OTPs, verification codes, `ignored` emails, raw PDF binary files | **Never stored in RAG / Disk** | Sensitive or irrelevant noise filtered out before indexing |

---

## Document Processing & Retrieval Pipeline

```mermaid
flowchart TB
    subgraph Ingest["Batch 1: Document Intelligence"]
        IN["Text / RawRecord / Base64 PDF"] --> FILTER{"OTP or Ignored?"}
        FILTER -->|Yes| SKIP["Skipped (Zero Vectors Stored)"]
        FILTER -->|No| PDF["If PDF: pypdf in BytesIO RAM -> Discard Raw PDF"]
        PDF --> MASK["Mask Card PAN (XXXX-XXXX-XXXX-1234) & CVV"]
        MASK --> HASH["Compute SHA-256 content_hash (Skip Unchanged)"]
    end

    subgraph Index["Batch 2: Section Chunking & pgvector"]
        HASH --> CHUNK["Document-Aware Chunking (statement_overview, fee_information, transaction_section, terms_and_conditions, receipt_details)"]
        CHUNK --> EMB["Gemini gemini-embedding-001 (1536 dims, L2-normalized, batch retry)"]
        EMB --> DB["PostgreSQL: financial_documents + document_chunks (HNSW Cosine + GIN FTS)"]
    end

    subgraph Query["Batch 3: Hybrid Search, Reranking & Grounded Q&A"]
        Q["POST /documents/search or /documents/query"] --> VEC["pgvector Cosine Search (Top Candidates)"]
        Q --> FTS["PostgreSQL websearch_to_tsquery FTS (Top Candidates)"]
        VEC --> RRF["Weighted Reciprocal Rank Fusion (0.65 sem + 0.35 kw)"]
        FTS --> RRF
        RRF --> RERANK["RerankService (RRF + Lexical + Bigrams + Section Fit + Recency)"]
        RERANK --> CITE["Build [C1..Cn] Provenance Citations"]
        CITE -->|"generate_answer=true"| LLM["Groq Grounded Synthesis (Reject Hallucinated Labels + Ledger Boundary Note)"]
    end
```

---

## Key Design Details

1. **In-Memory PDF Parsing Only**: `extract_pdf_text_in_memory` ([document_service.py](file:///d:/FDE_Training/Financial/app/modules/rag/document_service.py)) decodes base64 PDFs in `io.BytesIO`, extracts `[Page N]` tagged text (supporting optional password decryption), and immediately discards raw PDF bytes. Empty/scanned PDFs with no extractable text raise an explicit validation error rather than storing blank vectors.
2. **Document-Aware Chunking**: `chunk_document_text` ([chunking_service.py](file:///d:/FDE_Training/Financial/app/modules/rag/chunking_service.py)) preserves headings like `Statement Summary`, `Account Information`, `Fee Information`, `Transaction Details`, and `Terms and Conditions` across pages, keeping `page_number` and `token_count` metadata on every `DocumentChunk`.
3. **1536-Dimensional `pgvector` HNSW + FTS GIN**: Uses `EMBEDDING_DIMENSIONS = 1536` (`gemini-embedding-001`) so Neon PostgreSQL `pgvector` HNSW indexes stay cleanly under the 2000-dim limit while combining semantic recall with exact full-text search for merchant names, reference numbers, and card terms.
4. **Reranking & Citation Integrity**: `RerankService` ([reranking_service.py](file:///d:/FDE_Training/Financial/app/modules/rag/reranking_service.py)) boosts exact lexical phrases, numeric codes, and section-type alignment (e.g., fee queries boost `fee_information`). During grounded Q&A ([service.py](file:///d:/FDE_Training/Financial/app/modules/rag/service.py)), any citation label outside the retrieved `[C1..Cn]` set is discarded, and ledger-sum questions always trigger an explicit `evidence_boundary_note`.
