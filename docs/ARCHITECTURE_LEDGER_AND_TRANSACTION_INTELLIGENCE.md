# Ledger & Transaction Intelligence Architecture (Phase 4)

The core financial ledger separates liquid assets from credit card liabilities, records multi-source transaction provenance, prevents transfer double-counting, and enriches records across five structured intelligence pipelines.

---

## Core Financial Ledger Data Model

```mermaid
erDiagram
    User ||--o{ FinancialAccount : owns
    FinancialAccount ||--o| CreditCard : "links 1:1 (when credit_card)"
    FinancialAccount ||--o{ Transaction : holds
    Merchant ||--o{ MerchantAlias : has
    Merchant ||--o{ Transaction : "categorizes / identifies"
    Transaction ||--o{ TransactionSource : "evidenced by"
    Transaction ||--o{ TransactionMatch : "reconciles / links"
    FinancialAccount ||--o{ Statement : summarizes
    FinancialAccount ||--o{ Transfer : "from / to"
    FinancialAccount ||--o{ ScheduledSpend : schedules
```

### Sign & Double-Counting Rules
- **Accounts (`GET /api/v1/accounts/summary`)**: `bank`, `cash`, and `wallet` aggregate into `total_liquid_assets`; `credit_card` accounts aggregate separately into `credit_card_outstanding` and `available_credit = credit_limit - max(outstanding, 0)`.
- **Credit Card Cycles (`GET /api/v1/credit-cards/{id}/cycle`)**: Clamps short-month billing days cleanly (e.g., `statement_day=31` in February), computes active `[cycle_start, cycle_end]`, `next_statement_date`, `next_due_date`, net cycle spend, and utilization %.
- **Transfers (`POST /api/v1/transfers`)**: Creates paired `debit` and `credit` transactions with `kind = "transfer"` or `"card_payment"`. Expense aggregations exclude these kinds so moving money or paying a credit card bill never inflates spending. Reversals (`POST /transfers/{id}/reverse`) append compensating entries rather than mutating history.

---

## Phase 4 — Five Transaction Intelligence Batches

```mermaid
flowchart LR
    RAW["Raw Narration / Extracted Candidate"] --> B1["Batch 1: Normalize Text, Clean Merchant, Currency, Refs"]
    B1 --> B2["Batch 2: Resolve Canonical Merchant + Learn Alias"]
    B2 --> B3["Batch 3: Categorize (Rules -> Merchant -> Optional LLM)"]
    B3 --> B4["Batch 4: Match Duplicates, Refunds, Pending->Settled, Statements"]
    B4 --> B5["Batch 5: Detect Recurring Patterns & Forecast Cashflow"]
```

### Batch 1 — Transaction Normalization
- **Service**: [transaction_normalization_service.py](file:///d:/FDE_Training/Financial/app/services/transaction_normalization_service.py)
- **What it does**: Strips UPI/POS/NEFT/IMPS banking noise, standardizes currency codes (`Rs`/`₹` -> `INR`) and UTC timestamps, extracts reference/UTR numbers, cleans merchant display strings, and **preserves original descriptions** in `notes`.

### Batch 2 — Merchant Intelligence
- **Service & Models**: [merchant_service.py](file:///d:/FDE_Training/Financial/app/services/merchant_service.py), [merchant.py](file:///d:/FDE_Training/Financial/app/models/merchant.py)
- **What it does**: Resolves raw merchant text against built-in merchant catalogs and user-learned `MerchantAlias` rows using normalized keys and similarity scoring, binds `merchant_id`, associates default categories, and supports merging duplicate merchants (`POST /api/v1/merchants/{id}/merge`).

### Batch 3 — Transaction Categorization
- **Service**: [transaction_categorization_service.py](file:///d:/FDE_Training/Financial/app/services/transaction_categorization_service.py)
- **Categories**: `Food and dining`, `Groceries`, `Shopping`, `Transportation`, `Rent and utilities`, `Entertainment`, `Healthcare`, `Salary and income`, `Transfers`.
- **What it does**: Applies deterministic keyword/kind rules first, then resolved merchant category associations, then optional Groq LLM classification (`use_llm_fallback=true`) for uncertain items, recording confidence and provenance. Manual overrides (`POST /transactions/{id}/category-override`) teach the linked merchant for future transactions.

### Batch 4 — Advanced Matching & Reconciliation
- **Service**: [transaction_match_service.py](file:///d:/FDE_Training/Financial/app/services/transaction_match_service.py), [statement_service.py](file:///d:/FDE_Training/Financial/app/services/statement_service.py)
- **Capabilities**:
  - **Cross-Source Duplicate Detection**: Finds same-amount transactions across channels (e.g., Gmail alert + uploaded statement) within configurable hour windows and optionally consolidates `TransactionSource` records.
  - **Refund-to-Purchase Matching**: Links `refund` credits back to original `expense` purchases without deleting either record.
  - **Pending-to-Settled Matching**: Promotes `pending` holds to `reconciled` when settled posted transactions arrive.
  - **Statement Balance & Line Reconciliation**: Checks `opening + credits - debits` (bank) vs `opening + debits - credits` (card) and matches extracted statement lines.
  - **Human Review Queue**: Medium-confidence candidates (`suggested`) wait in `GET /api/v1/transaction-matches/review-queue` for explicit `/confirm` or `/reject`.

### Batch 5 — Recurring Detection & Forecasting
- **Service**: [scheduled_spend_service.py](file:///d:/FDE_Training/Financial/app/services/scheduled_spend_service.py)
- **What it does**: Strips temporal tokens (month names/years) from historical transactions, clusters recurring payees by median day gap (`weekly`, `monthly`, `quarterly`, `yearly`) and amount stability, classifies `subscription`, `rent`, `salary`, `emi`, `utility`, or `other`, persists `ScheduledSpend` rules, and forecasts upcoming inflows/outflows via `GET /api/v1/recurring/forecast`.
