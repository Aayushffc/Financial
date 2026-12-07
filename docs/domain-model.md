# Domain Model

This document defines the canonical data model, entity relationships, financial invariants, and ingestion/deduplication rules for the Financial Tracker API.

---

## 1. Core Architectural Principles

1. **Canonical Ledger vs. Provenance (`Transaction` vs. `TransactionSource`)**
   - A single real-world spend (for example, ₹500 on fries paid via UPI on a credit card) may arrive through up to three independent channels:
     1. Manual natural-language input (`"500 on fries"`).
     2. Real-time bank or credit card transaction alert email from Gmail.
     3. Monthly credit card or bank statement import.
   - All raw observations are preserved in `transaction_sources` and linked to **one canonical row** in `transactions` via `transaction_matches`.
   - Reports, budgets, balances, and AI advisor queries read strictly from canonical `transactions`, never from raw sources, so duplicate entries never inflate spend totals.

2. **Assets vs. Liabilities (`FinancialAccount` + `CreditCard`)**
   - `financial_accounts` models all money containers (`bank`, `cash`, `credit_card`, `wallet`).
   - `credit_cards` extends `financial_accounts` (1:1) with billing-cycle and liability metadata (`credit_limit`, `statement_day`, `payment_due_day`, `last_four_digits`).
   - **Rule:** Available liquid money equals the sum of `bank`, `cash`, and `wallet` balances. Credit card limits or negative card balances are tracked separately as **liabilities** and are never added to available cash.

3. **Self-Transfers & Card Bill Payments (`Transfer`)**
   - Moving money between your own accounts (e.g., Bank A → Bank B, Bank → Cash ATM withdrawal, or Bank → Credit Card bill payment) creates a `Transfer` linking the outgoing debit transaction and incoming credit transaction.
   - Transactions with `kind` in `{"transfer", "card_payment"}` are **excluded** from expense and income totals.

4. **Deterministic Core vs. AI Layer**
   - Balance math, billing cycle dates, self-transfer linking, and deterministic deduplication rules live in `app/services/` (`transaction_service.py`, `services/ingestion/transaction_matching_service.py`).
   - AI components in `app/agents/` (`spend_parser.py`, `financial_advisor.py` powered by Groq) handle natural-language extraction and advisory reasoning. Ambiguous matches may use `gemini-embedding-001` similarity or LLM scoring as an assistive signal recorded in `transaction_matches`.

5. **Precision & Timezones**
   - Monetary amounts use `NUMERIC(14, 2)` paired with an ISO-4217 `currency` code (default `INR`).
   - All timestamps are stored as `TIMESTAMPTZ` (UTC in PostgreSQL, converted using user timezone `Asia/Kolkata` for meal-time inference and daily/monthly rollups).

---

## 2. Entity Relationship Diagram

```mermaid
erDiagram
    USERS ||--o{ FINANCIAL_ACCOUNTS : owns
    USERS ||--o{ TRANSACTIONS : owns
    USERS ||--o{ TRANSACTION_SOURCES : owns
    USERS ||--o{ TRANSFERS : owns
    USERS ||--o{ STATEMENTS : owns
    USERS ||--o{ EMAIL_SYNCS : owns
    USERS ||--o{ BUDGETS : owns
    USERS ||--o{ SCHEDULED_SPENDS : owns
    USERS ||--o{ FINANCIAL_GOALS : owns

    FINANCIAL_ACCOUNTS ||--o| CREDIT_CARDS : extends
    FINANCIAL_ACCOUNTS ||--o{ TRANSACTIONS : holds
    FINANCIAL_ACCOUNTS ||--o{ STATEMENTS : generates
    FINANCIAL_ACCOUNTS ||--o{ SCHEDULED_SPENDS : funds
    FINANCIAL_ACCOUNTS ||--o{ TRANSFERS : from_account
    FINANCIAL_ACCOUNTS ||--o{ TRANSFERS : to_account

    STATEMENTS ||--o{ TRANSACTIONS : reconciles
    STATEMENTS ||--o{ TRANSACTION_SOURCES : parses
    EMAIL_SYNCS ||--o{ TRANSACTION_SOURCES : yields
    EMAIL_SYNCS ||--o{ STATEMENTS : delivers

    TRANSACTIONS ||--o{ TRANSACTION_SOURCES : evidenced_by
    TRANSACTION_SOURCES ||--o{ TRANSACTION_MATCHES : evaluated_in
    TRANSACTIONS ||--o{ TRANSACTION_MATCHES : candidate_for

    TRANSFERS ||--|| TRANSACTIONS : outgoing_tx
    TRANSFERS ||--|| TRANSACTIONS : incoming_tx
    SCHEDULED_SPENDS ||--o{ TRANSACTIONS : materializes
```

---

## 3. Entity Specifications

### 3.1 `users` (`app/models/user.py`)

Owner of all financial accounts, emails, and preferences.

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK (`UUIDPrimaryKeyMixin`) |
| `email` | `VARCHAR(320)` | Unique, not null |
| `full_name` | `VARCHAR(150)` | Nullable |
| `default_currency` | `VARCHAR(3)` | Not null, default `"INR"` |
| `timezone` | `VARCHAR(64)` | Not null, default `"Asia/Kolkata"` |
| `is_active` | `BOOLEAN` | Not null, default `true` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.2 `financial_accounts` (`app/models/financial_account.py`)

Shared container for bank accounts, cash wallets, digital wallets, and credit card accounts.

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `user_id` | `UUID` | FK → `users.id`, indexed; `UNIQUE (id, user_id)` for composite FKs |
| `name` | `VARCHAR(120)` | e.g., `"HDFC Savings"`, `"Cash Wallet"`, `"Axis Ace"` |
| `account_type` | `ENUM` | `bank` \| `cash` \| `credit_card` \| `wallet` |
| `institution` | `VARCHAR(120)` | Nullable (bank/issuer name) |
| `masked_number` | `VARCHAR(16)` | Nullable (e.g., last 4 digits `XX1234` for email matching) |
| `currency` | `VARCHAR(3)` | Not null, default `"INR"` |
| `current_balance` | `NUMERIC(14, 2)` | Positive for cash/bank assets; outstanding balance for cards |
| `balance_as_of` | `TIMESTAMPTZ` | Timestamp of last verified balance/statement snapshot |
| `is_active` | `BOOLEAN` | Not null, default `true` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.3 `credit_cards` (`app/models/credit_card.py`)

Card-specific billing cycle and limit configuration (1:1 with `financial_accounts` where `account_type = 'credit_card'`). Never stores full PAN or CVV.

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `user_id` | `UUID` | FK → `users.id`, indexed |
| `account_id` | `UUID` | Composite FK `(account_id, user_id) → financial_accounts(id, user_id)`, **unique**, not null |
| `card_network` | `ENUM` | `visa` \| `mastercard` \| `rupay` \| `amex` \| `diners` \| `other` |
| `last_four_digits` | `VARCHAR(4)` | Indexed, `CHECK (last_four_digits ~ '^[0-9]{4}$')` |
| `credit_limit` | `NUMERIC(14, 2)` | Not null, `CHECK (credit_limit > 0)` |
| `statement_day` | `SMALLINT` | `CHECK (statement_day BETWEEN 1 AND 31)` |
| `payment_due_day` | `SMALLINT` | `CHECK (payment_due_day BETWEEN 1 AND 31)` |
| `grace_period_days` | `SMALLINT` | Nullable (`CHECK (grace_period_days >= 0)`) |
| `is_active` | `BOOLEAN` | Not null, default `true` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.4 `transactions` (`app/models/transaction.py`)
The **canonical** financial ledger entry used for balances, budgets, habits, and advisor queries. Links to `financial_accounts` via single `account_id` (card details resolve through 1:1 `FinancialAccount → CreditCard`).

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK; `UNIQUE (id, user_id)` for composite FKs |
| `user_id` | `UUID` | FK → `users.id`, indexed |
| `account_id` | `UUID` | Composite FK `(account_id, user_id) → financial_accounts(id, user_id)` (`RESTRICT`), indexed |
| `direction` | `ENUM` | `debit` \| `credit` |
| `kind` | `ENUM` | `expense` \| `income` \| `transfer` \| `card_payment` \| `refund` |
| `amount` | `NUMERIC(14, 2)` | Not null, `CHECK (amount > 0)`; sign comes from `direction` |
| `currency` | `VARCHAR(3)` | Not null, default `"INR"` |
| `occurred_at` | `TIMESTAMPTZ` | Not null, indexed (`(user_id, occurred_at)`, `(account_id, occurred_at)`) |
| `merchant_name` | `VARCHAR(160)` | Normalized merchant/counterparty |
| `description` | `TEXT` | Clean human-readable description (e.g., `"Fries"`) |
| `category` | `VARCHAR(64)` | e.g., `"Food & Dining"`, `"Groceries"`, `"Utilities"` |
| `subcategory` | `VARCHAR(64)` | Nullable (e.g., `"Dinner"`, `"Snacks"`, `"Coffee"`) |
| `meal_context` | `ENUM` | Nullable: `breakfast` \| `lunch` \| `snack` \| `dinner` \| `late_night` |
| `payment_method` | `ENUM` | `cash` \| `upi` \| `credit_card` \| `debit_card` \| `net_banking` \| `auto_debit` \| `bank_transfer` |
| `status` | `ENUM` | `pending` \| `posted` \| `reconciled` |
| `notes` | `TEXT` | Nullable user notes |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

> **Note on Embeddings:** When semantic merchant/spend retrieval is implemented, a `pgvector` embedding column (for `gemini-embedding-001`) can live either on a dedicated `transaction_embeddings` table or directly on `transactions` so core queries remain lightweight.

### 3.5 `transaction_sources` (`app/models/transaction_source.py`)

Immutable provenance record for every input channel (Gmail alert, statement line, manual entry, CSV row).

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `user_id` | `UUID` | FK → `users.id`, indexed |
| `transaction_id` | `UUID` | Not null; composite FK `(transaction_id, user_id) → transactions(id, user_id)` (`CASCADE`), indexed |
| `raw_financial_record_id` | `UUID` | Nullable; composite FK `(raw_financial_record_id, user_id) → raw_financial_records(id, user_id)` (`SET NULL`), indexed |
| `source_type` | `ENUM` | `gmail_email` \| `bank_statement_line` \| `card_statement_line` \| `manual_nl` \| `manual_form` \| `csv_import` |
| `external_ref` | `VARCHAR(255)` | Not null; `UNIQUE (user_id, source_type, external_ref)` for idempotent normalization |
| `is_primary` | `BOOLEAN` | Not null, default `false` |
| `raw_text` | `TEXT` | Nullable (masked snippet or user NL input `"500 on fries"`) |
| `extracted_amount` | `NUMERIC(14, 2)` | Nullable |
| `extracted_currency` | `VARCHAR(3)` | Nullable |
| `extracted_at` | `TIMESTAMPTZ` | Timestamp extracted from email/statement/message |
| `extracted_payment_method` | `VARCHAR(32)` | Nullable |
| `extracted_account_hint` | `VARCHAR(64)` | e.g., last 4 digits or UPI handle |
| `reference_number` | `VARCHAR(64)` | Nullable (UPI Ref / UTR / RRN), indexed with `user_id` |
| `confidence` | `NUMERIC(4, 3)` | Nullable (`CHECK (confidence >= 0 AND confidence <= 1)`) |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.6 `transaction_matches` (`app/models/transaction_match.py`)

Audit log of duplicate/reconciliation evaluations linking a `TransactionSource` to a candidate `Transaction`.

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `source_id` | `UUID` | FK → `transaction_sources.id`, indexed |
| `candidate_transaction_id` | `UUID` | FK → `transactions.id`, indexed |
| `match_status` | `ENUM` | `auto_linked` \| `confirmed` \| `pending_review` \| `rejected` |
| `match_rule` | `VARCHAR(64)` | e.g., `exact_amount_window`, `upi_card_alert_link`, `statement_reconcile`, `llm_assisted` |
| `score` | `NUMERIC(4, 3)` | Similarity/confidence score (`0.000..1.000`) |
| `reason` | `TEXT` | Human-readable explanation of why it matched |
| `decided_at` | `TIMESTAMPTZ` | Nullable |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.7 `transfers` (`app/models/transfer.py`)

Represents internal movement of money between two accounts owned by the same user.

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `user_id` | `UUID` | FK → `users.id`, indexed |
| `from_account_id` | `UUID` | FK → `financial_accounts.id` |
| `to_account_id` | `UUID` | FK → `financial_accounts.id` |
| `outgoing_transaction_id` | `UUID` | FK → `transactions.id`, unique |
| `incoming_transaction_id` | `UUID` | FK → `transactions.id`, unique |
| `transfer_type` | `ENUM` | `self_transfer` \| `card_bill_payment` \| `cash_withdrawal` \| `cash_deposit` |
| `amount` | `NUMERIC(14, 2)` | Not null (`> 0`) |
| `occurred_at` | `TIMESTAMPTZ` | Not null |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.8 `statements` (`app/models/statement.py`)

Monthly bank or credit card statements used for cycle tracking, due dates, and reconciliation.

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `user_id` | `UUID` | FK → `users.id`, indexed |
| `account_id` | `UUID` | FK → `financial_accounts.id`, indexed |
| `email_sync_id` | `UUID` | Nullable FK → `email_syncs.id` |
| `period_start` | `DATE` | Billing/statement period start |
| `period_end` | `DATE` | Billing/statement period end |
| `statement_date` | `DATE` | Issue date |
| `due_date` | `DATE` | Nullable (required for credit card statements) |
| `opening_balance` | `NUMERIC(14, 2)` | Nullable |
| `closing_balance` | `NUMERIC(14, 2)` | Nullable |
| `total_due` | `NUMERIC(14, 2)` | Nullable (credit card statement balance) |
| `minimum_due` | `NUMERIC(14, 2)` | Nullable |
| `amount_paid` | `NUMERIC(14, 2)` | Default `0.00` |
| `status` | `ENUM` | `parsed` \| `reconciled` \| `paid` \| `partially_paid` \| `overdue` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.9 `email_syncs` (`app/models/email_sync.py`)

Tracks fetched Gmail messages and classification state for idempotent ingestion.

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `user_id` | `UUID` | FK → `users.id`, indexed |
| `gmail_message_id` | `VARCHAR(128)` | Unique per user |
| `gmail_thread_id` | `VARCHAR(128)` | Nullable |
| `history_id` | `VARCHAR(64)` | Nullable (Gmail incremental sync cursor) |
| `sender` | `VARCHAR(320)` | Email `From` header |
| `subject` | `VARCHAR(500)` | Email `Subject` |
| `received_at` | `TIMESTAMPTZ` | Email `Date` header |
| `classification` | `ENUM` | `bank_alert` \| `card_alert` \| `statement` \| `bill_reminder` \| `ignored` |
| `processing_status` | `ENUM` | `fetched` \| `classified` \| `extracted` \| `failed` \| `skipped` |
| `error_message` | `TEXT` | Nullable |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.10 `budgets` (`app/models/budget.py`)

Target spending limits by category or overall period for actual-vs-budget comparison and forecasting.

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `user_id` | `UUID` | FK → `users.id`, indexed |
| `name` | `VARCHAR(120)` | e.g., `"Monthly Food"`, `"Overall Monthly"` |
| `category` | `VARCHAR(64)` | Nullable (`null` = overall budget) |
| `period_type` | `ENUM` | `weekly` \| `monthly` \| `yearly` |
| `limit_amount` | `NUMERIC(14, 2)` | Not null (`> 0`) |
| `currency` | `VARCHAR(3)` | Default `"INR"` |
| `alert_threshold_pct` | `SMALLINT` | Default `80` |
| `is_active` | `BOOLEAN` | Default `true` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.11 `scheduled_spends` (`app/models/scheduled_spend.py`)

Recurring expenses, EMIs, subscriptions, and upcoming planned bills (consolidates recurring rules and scheduled spends in one table).

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `user_id` | `UUID` | FK → `users.id`, indexed |
| `account_id` | `UUID` | Nullable FK → `financial_accounts.id` |
| `name` | `VARCHAR(140)` | e.g., `"Netflix"`, `"Rent"`, `"Bike EMI"` |
| `category` | `VARCHAR(64)` | Not null |
| `expected_amount` | `NUMERIC(14, 2)` | Not null (`> 0`) |
| `frequency` | `ENUM` | `one_time` \| `weekly` \| `monthly` \| `quarterly` \| `yearly` |
| `next_due_date` | `DATE` | Indexed for upcoming-spend alerts |
| `auto_pay` | `BOOLEAN` | Default `false` |
| `is_active` | `BOOLEAN` | Default `true` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

### 3.12 `financial_goals` (`app/models/financial_goal.py`)

Savings targets and evaluated purchase goals powering the `"should I buy this?"` financial advisor.

| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | PK |
| `user_id` | `UUID` | FK → `users.id`, indexed |
| `name` | `VARCHAR(140)` | e.g., `"Emergency Fund"`, `"MacBook Pro"` |
| `goal_type` | `ENUM` | `savings` \| `purchase` \| `debt_payoff` |
| `target_amount` | `NUMERIC(14, 2)` | Not null |
| `current_amount` | `NUMERIC(14, 2)` | Default `0.00` |
| `target_date` | `DATE` | Nullable |
| `priority` | `SMALLINT` | Default `2` (`1=high, 2=medium, 3=low`) |
| `status` | `ENUM` | `active` \| `paused` \| `achieved` \| `cancelled` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `TimestampMixin` |

---

## 4. Key Domain Workflows

### 4.1 Duplicate Detection & Source Linking

```mermaid
flowchart LR
    A["Gmail alert email"] --> B["TransactionSource"]
    C["Manual NL entry: 500 on fries"] --> B
    D["Monthly card statement"] --> B
    B --> E["TransactionMatchingService"]
    E -->|"Exact amount + window + account/method"| F["Auto-link to canonical Transaction"]
    E -->|"Ambiguous candidate"| G["Pending TransactionMatch review"]
    E -->|"No match found"| H["Create canonical Transaction + link source"]
```

- **Cash entries** (`payment_method = 'cash'`) normally have no bank/card email source, so they create and stay a single canonical `Transaction`.
- **UPI / Credit Card manual entries** initially create a `Transaction` (`status = 'pending'`) with a `manual_nl` `TransactionSource`. When the Gmail alert email arrives within the matching window (same amount, compatible account/card/UPI method), `TransactionMatchingService` attaches the new `gmail_alert` `TransactionSource` to the existing canonical `Transaction` and promotes `status` to `'posted'`—zero duplicate spend.

### 4.2 Self-Transfer Identification

When an outgoing debit on Account A and an incoming credit on Account B (both owned by the same `user_id`) match on amount within a short time window (or carry explicit transfer/CC-bill keywords):

- Both transactions are marked `kind = 'transfer'` (or `'card_payment'`).
- A `Transfer` record links `outgoing_transaction_id` and `incoming_transaction_id`.
- Spend/budget/savings analytics automatically ignore internal transfers.

### 4.3 Credit Card Cycle & Due Date Rules
For any `CreditCard`:

- **Active billing cycle** is computed from `statement_day`: `[previous_statement_date + 1 day, next_statement_date]`.
- **Unbilled spend** sums canonical `debit` transactions on `account_id` within the active cycle (minus refunds).
- **Statement balance & next due date** come from the latest `Statement` (or `payment_due_day` / `grace_period_days` when a statement hasn't been parsed yet).

---

## 5. Phased Implementation Scope

- **Phase 1 (Step 2 & Step 3 — First Alembic Migration):**
  `users`, `financial_accounts`, `credit_cards`, `email_syncs`, `statements`, `transfers`, `transactions`, `transaction_sources`, `transaction_matches`.
- **Phase 2 (Budgets, Recurring & Goals):**
  `budgets`, `scheduled_spends`, `financial_goals` (plus optional `pgvector` embeddings for `gemini-embedding-001`).
