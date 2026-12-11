# End-to-end workflow and API smoke guide

This guide walks through the implemented product from startup to a grounded answer. It is an operational walkthrough, not a claim that every external integration is configured or that synthetic requests replace automated tests. For route schemas use the live `/docs`; for detailed behavior use [Features and workflows](FEATURES_AND_WORKFLOWS.md).

## 1. Start required processes

From `Financial/`:

```powershell
uv sync
uv run alembic upgrade head
uv run dev
```

In another terminal, run the durable job worker:

```powershell
uv run finance worker
```

From `Finance_FE/`, start the browser app with `npm run dev`. Visit `http://127.0.0.1:3000`; the API's Swagger UI is `http://127.0.0.1:8000/docs`.

Check API/database health:

```powershell
$BASE = "http://127.0.0.1:8000/api/v1"
Invoke-RestMethod "$BASE/health"
Invoke-RestMethod "$BASE/health/db"
```

## 2. Create a local user and authenticate

Use the frontend sign-up flow or register through the API. Avoid putting a real password in shell history.

```powershell
$auth = Invoke-RestMethod -Method Post "$BASE/auth/register" `
  -ContentType "application/json" `
  -Body (@{
    email = "dev@example.test"
    password = "replace-with-a-local-password"
    full_name = "Local Developer"
    default_currency = "INR"
    timezone = "Asia/Kolkata"
  } | ConvertTo-Json)
$TOKEN = $auth.access_token
$HEADERS = @{ Authorization = "Bearer $TOKEN" }
Invoke-RestMethod "$BASE/auth/me" -Headers $HEADERS
```

If that email already exists, call `/auth/login` instead. Protected routes use `$HEADERS` below.

## 3. Create accounts and inspect totals

The UI's Accounts screen can create bank/cash/wallet accounts and card details. Use the API or UI; credit card details extend a credit-card `FinancialAccount`.

```powershell
Invoke-RestMethod "$BASE/accounts" -Headers $HEADERS
Invoke-RestMethod "$BASE/accounts/summary" -Headers $HEADERS
Invoke-RestMethod "$BASE/credit-cards" -Headers $HEADERS
```

The summary separates liquid balances from credit card liabilities. It does not convert currencies.

## 4. Add and review ledger activity

The Transactions screen offers Ledger, Merchants, and Categories. A transaction has positive amount, direction, kind, status, account, date, currency, and optional merchant/category/source. Transfers and card payments are separate linked movements and should not be entered as purchases if using the Transfers screen.

```powershell
Invoke-RestMethod "$BASE/transactions?limit=20" -Headers $HEADERS
Invoke-RestMethod "$BASE/categories" -Headers $HEADERS
Invoke-RestMethod "$BASE/recurring/forecast?horizon_days=30" -Headers $HEADERS
```

For an account that has transactions, `/insights/dashboard` provides dashboard summaries. Missing transaction history naturally means empty or zero totals; it does not indicate a failed SQL calculation.

## 5. Import a bank or card statement

Use Statements → Upload CSV/PDF. The workflow queues a background preview; the worker must be running. The PDF password is entered only when the parser reports a protected file. Review the detected account, statement period/balances, reconciliation warnings, and row checkboxes. **Approve N & Import** commits only the included rows.

The equivalent API routes are:

1. `POST /statements/import/preview-job` with `file_name`, `content_base64`, optional `account_id`, `password`, and `use_llm`.
2. Poll `GET /statements/import/jobs/{job_id}` until the preview result is complete.
3. Submit the reviewed fields/rows to `POST /statements/import/commit-job`.
4. Poll the returned job ID for the commit result.

Use `/statements/import/preview-attachment-job/{attachment_id}` for a synced Gmail statement file. The commit registers statement metadata, creates or reconciles transactions and statement sources, may update account balance from the statement closing balance, optionally indexes statement wording, and reports skipped/merged/removed counts. See the [statement import guide](STATEMENT_IMPORT_GUIDE.md) for exact rules and troubleshooting.

## 6. Connect Gmail (optional)

Configure Google OAuth credentials and redirect URI first. The Connections screen starts OAuth, verifies a connection, queues a backfill, and displays job progress. The backend requests Gmail read-only access. Sync stores source email records; it does not automatically mean every email is a ledger transaction. Classification/extraction and review/promotion are separate stages.

Inspect state through:

```powershell
Invoke-RestMethod "$BASE/integrations" -Headers $HEADERS
Invoke-RestMethod "$BASE/ingestion/jobs?limit=20" -Headers $HEADERS
Invoke-RestMethod "$BASE/ingestion/records?limit=20" -Headers $HEADERS
```

See [Gmail architecture](ARCHITECTURE_EMAIL_INGESTION.md) for retries, cursors, stages, and retention.

## 7. Index and query documents (optional AI credentials)

Documents accepts PDF, pasted text, and eligible synced email/attachment content. Text is sanitized, OTP-like content is filtered, and extracted text is chunked. Gemini embeddings enable semantic/hybrid retrieval; keyword search can operate without Gemini. Uploaded PDF bytes are processed in memory.

```powershell
$search = Invoke-RestMethod -Method Post "$BASE/documents/search" `
  -Headers $HEADERS -ContentType "application/json" `
  -Body (@{ query = "annual fee and late payment charge"; mode = "keyword"; top_k = 5 } | ConvertTo-Json)
$search
```

The Documents UI supports ingest, search, citations, and document inspection. For embedded document Q&A, configure Groq; for semantic retrieval/indexing, configure Gemini. See [RAG architecture](ARCHITECTURE_RAG_AND_DOCUMENT_INTELLIGENCE.md).

## 8. Ask the assistant and inspect the trace

The Assistant page persists conversation turns. Ask questions about ledger totals, card cycles, upcoming recurring rules, or document wording. Data must first exist in the relevant ledger/document store.

```powershell
$answer = Invoke-RestMethod -Method Post "$BASE/assistant/ask" `
  -Headers $HEADERS -ContentType "application/json" `
  -Body (@{ question = "How much did I spend on food last month compared with the month before?"; include_trace = $true } | ConvertTo-Json)
$answer | ConvertTo-Json -Depth 12
```

Inspect `intent`, `grounded`, `confidence`, `used_tools`, `sources`, `citations`, `warnings`, and optional `trace`. Use `/assistant/chat` for persisted turns and `/assistant/conversations/{id}` to inspect history. A follow-up with conversation context can resolve “What about groceries?”; a one-shot question may correctly ask for clarification.

## 9. Diagnose an empty result or benchmark failure

Check each layer in order:

1. Did data import successfully for this user? Inspect transaction/document lists and import/job result.
2. Does the data have the expected account, date, currency, category, direction, and kind?
3. Is the requested data structured (SQL tools) or document wording (RAG)?
4. Did the assistant choose the expected tool? Inspect the trace and `/evaluation/benchmark-cases`.
5. Did the tool return data or an error? Check `warnings`, tool result, and source summary.
6. For a queued job, is the worker running and is the job `pending`, `running`, `completed`, `partial_success`, or `failed`?

The six agent benchmark cases include SQL, RAG, and contextual clarification. A failed benchmark should be diagnosed by stage (routing, execution, data, retrieval, or synthesis), not only by aggregate pass rate. Evaluation uses the current user's real data and can call configured AI services.

## 10. Security and operating discipline

Never commit `.env` or `.env.local`, echo tokens/passwords, use real payment credentials in sample requests, or paste raw statements into logs. Test tenant boundaries using two disposable accounts. For deployment, keep the API and worker on the same backend version/database and configure the frontend API URL, API CORS origin, frontend redirect URL, and OAuth callback consistently.
