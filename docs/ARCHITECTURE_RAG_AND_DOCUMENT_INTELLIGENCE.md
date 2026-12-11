# Financial document intelligence and RAG

FinSight stores structured financial facts in the ledger and uses retrieval-augmented generation (RAG) for text that needs to be read: statement clauses, fee schedules, receipt wording, notices, and email/document explanations. A vector search result is evidence, not a replacement for account or transaction SQL.

## Document lifecycle

```mermaid
flowchart TD
  IN[PDF, pasted text, or eligible raw email] --> DECODE[Decode and extract text]
  DECODE --> NOISE{OTP, verification, or ignored content?}
  NOISE -->|yes| SKIP[Return skipped; do not index]
  NOISE -->|no| SAN[Normalize text and redact sensitive values]
  SAN --> HASH[Compute content hash / deduplicate]
  HASH --> SECTION[Detect document type and section headings]
  SECTION --> CHUNK[Create bounded text chunks with page/section metadata]
  CHUNK --> EMB[Gemini text embeddings when configured]
  EMB --> STORE[(financial_documents + document_chunks)]
  Q[Question] --> SEARCH[Semantic, keyword, or hybrid retrieval]
  STORE --> SEARCH
  SEARCH --> RANK[Rank/fuse candidates and optionally rerank]
  RANK --> CITE[Return chunk excerpts and citations]
  CITE --> SYNTH[Optional grounded Groq answer]
```

## Ingestion paths

- **Text:** `POST /documents/ingest-text` sanitizes supplied text, applies OTP/noise checks, computes a content hash, creates document metadata, chunks it, and embeds when requested/configured.
- **PDF:** `POST /documents/ingest-pdf` accepts base64 PDF bytes, extracts text with `pypdf` from memory, then follows the text indexing pipeline. Raw PDF bytes are not saved as a file.
- **Synced email:** `POST /documents/ingest-raw-record/{id}` promotes eligible email content to a `FinancialDocument`. OTP/ignored content is rejected or skipped.
- **Statement import:** optionally sends the imported statement file bytes through document extraction/indexing after ledger commit so the assistant can answer statement-specific language questions. This indexing is distinct from statement-row transaction writes.

The stored `FinancialDocument` contains metadata and cleaned text. `DocumentChunk` rows store bounded passages, optional embeddings, and metadata such as page, section, dates, source, and account. Content hashes support idempotent ingest/re-embed decisions.

## Retrieval

`DocumentRetrievalService` scopes candidates to the current user and applies optional filters for document/account/date/section/type.

- **Keyword:** PostgreSQL full-text search. It does not require Gemini credentials.
- **Semantic:** Embed the query and rank by pgvector similarity. It requires a configured Gemini key; otherwise the endpoint returns an external-service configuration error.
- **Hybrid:** Runs semantic retrieval when available and keyword retrieval, fuses ranked results with reciprocal rank fusion, then optionally reranks using lexical overlap, query/section fit, and recency signals.

Candidate count is bounded from `top_k`; response count remains bounded by `top_k`. The RAG tool calls evidence retrieval with answer generation disabled so the assistant's graph can synthesize once from the returned evidence.

## Citations and answer boundary

Each retrieved passage is returned with its document title/id, chunk, optional page number, and section. Query responses assign labels like `[C1]` and include evidence sufficiency and a boundary note. When `generate_answer=true`, the Groq synthesis prompt receives the retrieved passages and must cite those labels; hallucinated labels are not accepted as valid references. Answers also state the limit of available document evidence. A statement passage can explain a fee but does not prove the user's current balance; use ledger SQL for that.

## Sensitive content handling

The document pipeline filters OTP/verification noise and masks card/PAN/CVV-like values before indexing. The PDF parser processes bytes in memory. Gmail attachment metadata may be persisted, but file bytes are not written to local disk by these ingestion flows. Do not enable external tracing or send documents to model providers without considering the configured provider's data handling.

## Configuration and failure modes

- `GEMINI_API_KEY` and `EMBEDDING_MODEL` configure embeddings. A missing key prevents semantic search and embedding but leaves keyword search available.
- `GROQ_API_KEY` is required only when asking the RAG service to synthesize an answer directly or when the LangGraph assistant needs model synthesis; evidence-only keyword search does not require it.
- Image-only/scanned PDFs have no extractable text without OCR. Encrypted PDFs require the correct password for extraction. Unsupported font encodings/layouts can reduce extracted text quality; inspect extracted content and parser warnings rather than assuming indexing succeeded.
- Embedding/indexing status is recorded on the document. Search can only return successfully indexed content.

## Code map

- [`document_service.py`](../app/modules/rag/document_service.py) — ingest, sanitize, PDF extraction, document metadata.
- [`chunking_service.py`](../app/modules/rag/chunking_service.py) — section-aware chunk generation.
- [`embedding_service.py`](../app/modules/rag/embedding_service.py) — embedding and persistence orchestration.
- [`retrieval_service.py`](../app/modules/rag/retrieval_service.py) — semantic/keyword retrieval and fusion.
- [`reranking_service.py`](../app/modules/rag/reranking_service.py) — final ranking adjustments.
- [`service.py`](../app/modules/rag/service.py) and [`prompts.py`](../app/modules/rag/prompts.py) — citations and grounded query synthesis.
- Models: [`financial_document.py`](../app/models/financial_document.py).

Related guides: [AI/LangGraph](ARCHITECTURE_AI_AGENT_MCP_EVAL_SECURITY.md), [statement import](STATEMENT_IMPORT_GUIDE.md), and [API reference](API_REFERENCE.md).
