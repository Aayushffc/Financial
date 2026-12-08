# FinSight AI — Complete API Reference (`/api/v1`)

Base URL (local dev): `http://127.0.0.1:8000/api/v1`  
Interactive OpenAPI docs: `http://127.0.0.1:8000/docs`

> Every route below (except `/health`, `/health/db`, and `/integrations/gmail/callback`) scopes reads and writes strictly to `CurrentUser` (`user.id`). Cross-user IDs return `404 Not Found`.

---

## 1. Health & Readiness (`health`)

| Method | Path | Role & Internal Behavior | Response |
|---|---|---|---|
| `GET` | `/api/v1/health` | Liveness probe returning service name and app version from settings | `{"status", "service", "version"}` |
| `GET` | `/api/v1/health/db` | Executes `SELECT 1` against Neon PostgreSQL; raises `503 DatabaseError` on failure | `{"status": "ok", "database": "connected"}` |

---

## 2. Gmail OAuth Integrations (`integrations`)

Source: [integrations.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/integrations.py)

| Method | Path | Role & Internal Behavior | Key Inputs | Response |
|---|---|---|---|---|
| `GET` | `/api/v1/integrations` | List user's connected integrations | Optional query `provider` (`gmail`) | `ConnectionListResponse` |
| `GET` | `/api/v1/integrations/gmail/connect` | Generate Google OAuth consent URL with signed HMAC state token | `login_hint`, `redirect` (bool), `next_url` | `GmailConnectResponse` or `307 Redirect` |
| `GET` | `/api/v1/integrations/gmail/callback` | Verify HMAC state, exchange auth `code`, Fernet-encrypt tokens into `oauth_credentials`, save `FinancialConnection` | `code`, `state`, `error` | `FinancialConnectionResponse` or `307 Redirect` |
| `GET` | `/api/v1/integrations/{connection_id}` | Fetch single connection status & sync cursor metadata | Path `connection_id` | `FinancialConnectionResponse` |
| `POST` | `/api/v1/integrations/{connection_id}/verify` | Fetch live Gmail profile (`messages_total`, `threads_total`, `history_id`), auto-refreshing expired OAuth tokens | Path `connection_id` | `GmailProfileVerifyResponse` |
| `DELETE` | `/api/v1/integrations/{connection_id}` | Attempt remote token revocation with Google, scrub encrypted tokens, mark disconnected | Path `connection_id` | `DisconnectResponse` |

---

## 3. Email Ingestion & Raw Records (`ingestion`)

Source: [ingestion.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/ingestion.py)

| Method | Path | Role & Internal Behavior | Key Inputs | Response |
|---|---|---|---|---|
| `POST` | `/api/v1/ingestion/gmail/sync` | Run checkpointed Gmail sync (`historyId` incremental or query lookback), store `RawFinancialRecord` + `EmailAttachment` metadata, optionally classify & extract | `connection_id`, `query`, `lookback_days`, `use_default_query`, `max_messages`, `full_sync`, `auto_process`, `use_llm_fallback` | `GmailSyncSummaryResponse` |
| `GET` | `/api/v1/ingestion/sync-state/{connection_id}` | Inspect `EmailSync` cursor (`last_history_id`, `last_synced_at`) and latest `IngestionJob` | Path `connection_id` | `EmailSyncStateResponse` |
| `GET` | `/api/v1/ingestion/jobs` | List `IngestionJob` history with status filtering | `connection_id`, `status`, `limit`, `offset` | `IngestionJobListResponse` |
| `GET` | `/api/v1/ingestion/jobs/{job_id}` | Inspect single job counters (`fetched`, `skipped_existing`, `classified`, `extracted`, `ignored`, `failed`) | Path `job_id` | `IngestionJobResponse` |
| `POST` | `/api/v1/ingestion/jobs/{job_id}/retry` | Resume failed/partial job from saved `page_token_checkpoint` | Optional `RetryJobRequest` | `GmailSyncSummaryResponse` |
| `POST` | `/api/v1/ingestion/records/classify` | Classify pending `fetched` raw records (`transactional`, `bill_or_statement`, `promotional`, `otp`, `ignored`) | `connection_id`, `limit` | `RecordStageRunResponse` |
| `POST` | `/api/v1/ingestion/records/extract` | Extract transaction candidates from `classified` records via regex + optional Groq fallback | `connection_id`, `limit`, `use_llm_fallback` | `RecordStageRunResponse` |
| `POST` | `/api/v1/ingestion/records/retry-failed` | Re-run extraction on `failed` raw records | `RecordStageRunRequest` | `RecordStageRunResponse` |
| `GET` | `/api/v1/ingestion/records` | List stored raw email records | `connection_id`, `ingestion_job_id`, `classification`, `processing_status`, `limit`, `offset` | `RawRecordListResponse` |
| `GET` | `/api/v1/ingestion/records/{record_id}` | Full raw email text, extracted payload, and attachment metadata | Path `record_id` | `RawFinancialRecordResponse` |
| `POST` | `/api/v1/ingestion/records/{record_id}/attachments/{attachment_id}/inspect` | Download Gmail attachment in RAM, hash SHA-256, detect format & password protection without storing bytes | Path `record_id`, `attachment_id` | `AttachmentInspectionResponse` |

---

## 4. Accounts & Credit Cards (`accounts`, `credit-cards`)

Sources: [accounts.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/accounts.py), [credit_cards.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/credit_cards.py)

| Method | Path | Role & Internal Behavior | Key Inputs | Response |
|---|---|---|---|---|
| `GET` | `/api/v1/accounts/summary` | Separate liquid assets (`bank`, `cash`, `wallet`) from `credit_card` outstanding, limits, available credit, and `net_position` | — | `AccountBalanceSummaryResponse` |
| `GET` | `/api/v1/accounts` | List user accounts | `account_type`, `active_only` | `FinancialAccountListResponse` |
| `POST` | `/api/v1/accounts` | Create `bank`, `cash`, `wallet`, or `credit_card` account | `name`, `account_type`, `institution`, `masked_number`, `currency`, `current_balance` | `FinancialAccountResponse` |
| `GET` | `/api/v1/accounts/{account_id}` | Get one account and linked card summary if present | Path `account_id` | `FinancialAccountResponse` |
| `PATCH` | `/api/v1/accounts/{account_id}` | Update balance, institution, masked number, currency, or active flag | `FinancialAccountUpdate` | `FinancialAccountResponse` |
| `GET` | `/api/v1/credit-cards` | List user credit cards with linked accounts | `active_only` | `CreditCardListResponse` |
| `POST` | `/api/v1/credit-cards` | Register a credit card (links to existing `credit_card` account or provisions one automatically) | `card_network`, `last_four_digits`, `credit_limit`, `statement_day`, `payment_due_day`, `grace_period_days` | `CreditCardResponse` |
| `GET` | `/api/v1/credit-cards/{card_id}` | Get one credit card | Path `card_id` | `CreditCardResponse` |
| `PATCH` | `/api/v1/credit-cards/{card_id}` | Update limit, billing days, network, or active state | `CreditCardUpdate` | `CreditCardResponse` |
| `GET` | `/api/v1/credit-cards/{card_id}/cycle` | Compute current billing window `[cycle_start, cycle_end]`, `next_statement_date`, `next_due_date`, cycle debits/credits, available credit, and utilization % | Optional query `as_of` | `CreditCardCycleSummaryResponse` |

---

## 5. Transactions, Normalization, Categorization & Merchants (`transactions`, `merchants`, `categories`)

Sources: [transactions.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/transactions.py), [merchants.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/merchants.py), [categories.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/categories.py)

| Method | Path | Role & Internal Behavior | Key Inputs | Response |
|---|---|---|---|---|
| `GET` | `/api/v1/transactions` | List canonical ledger transactions with filters | `account_id`, `kind`, `direction`, `category`, `status`, `start_at`, `end_at`, `limit`, `offset` | `TransactionListResponse` |
| `POST` | `/api/v1/transactions` | Create canonical transaction with initial `TransactionSource` (idempotent on `source_type` + `external_ref`) & duplicate hints | `TransactionCreate` | `TransactionCreateResponse` |
| `GET` | `/api/v1/transactions/{transaction_id}` | Fetch transaction with linked account & all provenance sources | Path `transaction_id` | `TransactionResponse` |
| `PATCH` | `/api/v1/transactions/{transaction_id}` | Update mutable fields | `TransactionUpdate` | `TransactionResponse` |
| `DELETE` | `/api/v1/transactions/{transaction_id}` | Delete transaction owned by user | Path `transaction_id` | `204 No Content` |
| `POST` | `/api/v1/transactions/normalize` | Stateless preview: normalize narration, merchant, date, currency, reference numbers | `TransactionNormalizeRequest` | `NormalizedTransactionResult` |
| `POST` | `/api/v1/transactions/normalize-record/{raw_record_id}` | Preview normalization on an ingested `RawFinancialRecord` without mutating raw data | Path `raw_record_id` | `NormalizedTransactionResult` |
| `POST` | `/api/v1/transactions/{transaction_id}/normalize` | Normalize a stored transaction, cleaning description/merchant & preserving original text in `notes` | Optional `TransactionNormalizeApplyRequest` | `TransactionResponse` |
| `POST` | `/api/v1/transactions/{transaction_id}/resolve-merchant` | Resolve noisy merchant text into canonical `Merchant` (`merchant_id`, aliases) & optionally fill category | Query `apply_category_if_empty` | `TransactionResponse` |
| `POST` | `/api/v1/transactions/{transaction_id}/categorize` | Classify transaction using deterministic rules, merchant defaults, and optional Groq fallback | Optional `TransactionCategorizeApplyRequest` | `TransactionCategorizeApplyResponse` |
| `POST` | `/api/v1/transactions/categorize-batch` | Batch-classify uncategorized user transactions | `TransactionBatchCategorizeRequest` | `TransactionBatchCategorizeResponse` |
| `POST` | `/api/v1/transactions/{transaction_id}/category-override` | Apply manual category override and teach linked merchant default | `CategoryOverrideRequest` | `TransactionCategorizeApplyResponse` |
| `POST` | `/api/v1/transactions/{transaction_id}/sources` | Attach another evidence source (e.g., statement line matching an email alert) | `TransactionSourceCreate` | `TransactionSourceResponse` |
| `GET` | `/api/v1/merchants` | List user's canonical merchants | `search`, `category`, `limit`, `offset` | `MerchantListResponse` |
| `POST` | `/api/v1/merchants` | Create canonical merchant + optional aliases | `MerchantCreate` | `MerchantResponse` |
| `POST` | `/api/v1/merchants/resolve` | Resolve raw merchant string with alias matching, similarity score, and category mapping | `MerchantResolveRequest` | `MerchantResolutionResponse` |
| `GET` | `/api/v1/merchants/{merchant_id}` | Get merchant and aliases | Path `merchant_id` | `MerchantResponse` |
| `PATCH` | `/api/v1/merchants/{merchant_id}` | Update canonical name, category, or confirmation flag | `MerchantUpdate` | `MerchantResponse` |
| `POST` | `/api/v1/merchants/{merchant_id}/aliases` | Add alias pattern to merchant | `MerchantAliasCreate` | `MerchantAliasResponse` |
| `POST` | `/api/v1/merchants/{merchant_id}/merge` | Merge duplicate `source_merchant_id` (aliases + transactions) into target | `source_merchant_id` | `MerchantResponse` |
| `GET` | `/api/v1/categories` | Return canonical category & subcategory taxonomy | — | `CategoryTaxonomyResponse` |
| `POST` | `/api/v1/categories/classify` | Preview categorization on arbitrary merchant/description/direction | `TransactionCategorizeRequest` | `TransactionCategorizationResult` |

---

## 6. Transfers, Statements, Matching & Recurring (`transfers`, `statements`, `transaction-matches`, `recurring`)

Sources: [transfers.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/transfers.py), [statements.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/statements.py), [transaction_matches.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/transaction_matches.py), [recurring.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/recurring.py)

| Method | Path | Role & Internal Behavior | Key Inputs | Response |
|---|---|---|---|---|
| `GET` | `/api/v1/transfers` | List internal transfers & card bill settlements | `transfer_type`, `status`, `account_id`, `limit`, `offset` | `TransferListResponse` |
| `POST` | `/api/v1/transfers` | Create paired debit + credit transactions (`transfer` or `card_payment`) with zero expense inflation | `from_account_id`, `to_account_id`, `amount`, `occurred_at`, `transfer_type` | `TransferResponse` |
| `GET` | `/api/v1/transfers/{transfer_id}` | Get single transfer | Path `transfer_id` | `TransferResponse` |
| `POST` | `/api/v1/transfers/{transfer_id}/reverse` | Post compensating reversal entries preserving audit history | Optional `reason` | `TransferResponse` |
| `GET` | `/api/v1/statements` | List registered bank/card statement metadata | `account_id`, `statement_type`, `processing_status`, `limit`, `offset` | `StatementListResponse` |
| `POST` | `/api/v1/statements` | Register statement metadata by SHA-256 `file_hash` (duplicate hash detection) | `StatementCreate` | `StatementCreateResponse` |
| `POST` | `/api/v1/statements/upload` | Hash base64 statement bytes in memory and register metadata / detect duplicate | `StatementUploadRequest` | `StatementCreateResponse` |
| `GET` | `/api/v1/statements/{statement_id}` | Get statement metadata | Path `statement_id` | `StatementResponse` |
| `PATCH` | `/api/v1/statements/{statement_id}` | Update opening/closing balances, dates, or status | `StatementUpdate` | `StatementResponse` |
| `GET` | `/api/v1/statements/{statement_id}/reconcile` | Reconcile ledger transactions against statement opening/closing balances | Path `statement_id` | `StatementReconciliationResponse` |
| `POST` | `/api/v1/statements/{statement_id}/reconcile-lines` | Match extracted statement lines against canonical ledger transactions | `StatementReconcileLinesRequest` | `StatementReconcileLinesResponse` |
| `GET` | `/api/v1/transaction-matches` | List `TransactionMatch` records | `status`, `transaction_id`, `statement_id`, `limit`, `offset` | `TransactionMatchListResponse` |
| `GET` | `/api/v1/transaction-matches/review-queue` | List uncertain `suggested` matches with side-by-side snapshots for review | `limit`, `offset` | `MatchReviewQueueResponse` |
| `POST` | `/api/v1/transaction-matches/refunds/match` | Link refund credits back to original expense purchases | `RefundMatchRequest` | `RefundMatchScanResponse` |
| `POST` | `/api/v1/transaction-matches/duplicates/scan` | Detect cross-source duplicates (optionally consolidate provenance) | `DuplicateScanRequest` | `DuplicateScanResponse` |
| `POST` | `/api/v1/transaction-matches/pending/match` | Match pending holds against posted settled transactions | `PendingToSettledScanRequest` | `PendingToSettledScanResponse` |
| `POST` | `/api/v1/transaction-matches/evaluate` | Score incoming candidate against existing ledger transactions | `CandidateMatchEvaluateRequest` | `CandidateMatchEvaluateResponse` |
| `POST` | `/api/v1/transaction-matches` | Create manual suggested match | `TransactionMatchCreate` | `TransactionMatchResponse` |
| `GET` | `/api/v1/transaction-matches/{match_id}` | Get single match | Path `match_id` | `TransactionMatchResponse` |
| `POST` | `/api/v1/transaction-matches/{match_id}/confirm` | Confirm match, attach/consolidate provenance sources, mark reconciled | Optional `reason` | `TransactionMatchResponse` |
| `POST` | `/api/v1/transaction-matches/{match_id}/reject` | Reject match, keeping transactions separate | Optional `reason` | `TransactionMatchResponse` |
| `GET` | `/api/v1/recurring` | List detected and manual recurring rules | `pattern_kind`, `frequency`, `active_only`, `limit`, `offset` | `ScheduledSpendListResponse` |
| `POST` | `/api/v1/recurring` | Create manual recurring rule (rent, subscription, EMI, salary, utility) | `ScheduledSpendCreate` | `ScheduledSpendResponse` |
| `POST` | `/api/v1/recurring/detect` | Scan transaction history for cadence/amount patterns & persist rules | `RecurringDetectionRequest` | `RecurringDetectionResponse` |
| `GET` | `/api/v1/recurring/forecast` | Project expected recurring inflows, outflows, and net cashflow | `horizon_days`, `as_of` | `RecurringForecastResponse` |
| `GET` | `/api/v1/recurring/{rule_id}` | Get single rule | Path `rule_id` | `ScheduledSpendResponse` |
| `PATCH` | `/api/v1/recurring/{rule_id}` | Update rule | `ScheduledSpendUpdate` | `ScheduledSpendResponse` |
| `DELETE` | `/api/v1/recurring/{rule_id}` | Delete rule | Path `rule_id` | `204 No Content` |

---

## 7. Financial Documents & RAG (`documents`)

Source: [documents.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/documents.py)

| Method | Path | Role & Internal Behavior | Key Inputs | Response |
|---|---|---|---|---|
| `GET` | `/api/v1/documents` | List cleaned `FinancialDocument` records | `document_type`, `indexing_status`, `account_id`, `limit`, `offset` | `FinancialDocumentListResponse` |
| `POST` | `/api/v1/documents/ingest-text` | Filter OTPs, mask PAN/CVV, deduplicate via `content_hash`, chunk sections, and embed with Gemini `pgvector` | `TextDocumentIngestRequest` | `FinancialDocumentIngestResponse` |
| `POST` | `/api/v1/documents/ingest-pdf` | Decode base64 PDF strictly in memory (`pypdf`), extract page-tagged text, discard PDF bytes, mask/chunk/embed | `PdfDocumentIngestRequest` | `FinancialDocumentIngestResponse` |
| `POST` | `/api/v1/documents/ingest-raw-record/{raw_record_id}` | Promote an email `RawFinancialRecord` into RAG index while skipping OTP/ignored emails | Path `raw_record_id`, query `auto_index` | `FinancialDocumentIngestResponse` |
| `POST` | `/api/v1/documents/search` | Search chunks via `hybrid` (RRF + rerank), `semantic` (`pgvector`), or `keyword` (Postgres FTS) | `DocumentSearchRequest` | `DocumentSearchResponse` |
| `POST` | `/api/v1/documents/query` | Retrieve reranked chunks, build `[C1..Cn]` page/section citations, enforce ledger boundary, and optionally synthesize answer (`generate_answer=true`) | `DocumentQueryRequest` | `DocumentQueryResponse` |
| `GET` | `/api/v1/documents/{document_id}` | Get cleaned document and chunks | Path `document_id` | `FinancialDocumentResponse` |
| `POST` | `/api/v1/documents/{document_id}/embed` | Chunk and embed stored document (skips unchanged hashes unless `force=true`) | Optional `{"force": bool}` | `EmbedDocumentResponse` |

---

## 8. AI Tool Layer, LangGraph Assistant, Conversations, MCP & Evaluation

Sources: [ai_tools.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/ai_tools.py), [assistant.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/assistant.py), [mcp.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/mcp.py), [evaluation.py](file:///d:/FDE_Training/Financial/app/api/v1/endpoints/evaluation.py)

| Method | Path | Role & Internal Behavior | Key Inputs | Response |
|---|---|---|---|---|
| `GET` | `/api/v1/ai-tools` | List all 9 read-only financial & RAG tools with JSON schemas | — | `ToolCatalogResponse` |
| `POST` | `/api/v1/ai-tools/invoke` | Rate-limited direct execution of one read-only tool bound to `CurrentUser` (rejects `user_id` injection) | `tool_name`, `arguments` | `ToolInvocationResult` |
| `GET` | `/api/v1/assistant/metrics` | Live AI execution, latency, blocked prompt-injection, and rate-limit counters | — | JSON observability snapshot |
| `POST` | `/api/v1/assistant/ask` | Single-turn LangGraph orchestration across SQL + RAG tools with guardrails, tool cap, timeout, and output redaction | `question`, `max_steps`, `include_trace` | `AgentAnswerResponse` |
| `GET` | `/api/v1/assistant/conversations` | List user conversations | `include_archived`, `limit`, `offset` | `ConversationListResponse` |
| `POST` | `/api/v1/assistant/conversations` | Create a new persistent conversation | Optional `title` | `ConversationResponse` |
| `GET` | `/api/v1/assistant/conversations/{conversation_id}` | Fetch conversation and chronological message history | Path `conversation_id` | `ConversationResponse` |
| `DELETE` | `/api/v1/assistant/conversations/{conversation_id}` | Archive conversation | Path `conversation_id` | `ConversationResponse` |
| `POST` | `/api/v1/assistant/chat` | Multi-turn conversational turn loading recent turns & `context_summary`, running LangGraph, persisting user & assistant rows | `question`, optional `conversation_id`, `title`, `max_steps`, `include_trace` | `ConversationTurnResponse` |
| `GET` | `/api/v1/mcp/manifest` | Inspect tools, resources, and prompts registered on `MCPServer` | — | MCP manifest JSON |
| `GET` | `/api/v1/evaluation/benchmark-cases` | Return curated SQL, RAG, and clarification benchmark suite | — | `list[AgentEvalCase]` |
| `POST` | `/api/v1/evaluation/run-rag` | Measure RAG `Recall@K`, `MRR`, and `section_accuracy` | `RagEvalRequest` | `RagEvalReport` |
| `POST` | `/api/v1/evaluation/run-agent` | Run LangGraph evaluation cases and report `pass_rate`, tool precision/recall, and latency | Optional `AgentEvalSuiteRequest` | `AgentEvalReport` |
