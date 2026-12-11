# Ledger and transaction intelligence

The ledger is the structured source for balances and analytics. The central rule is one canonical `Transaction` per real-world event, with one or more `TransactionSource` rows documenting evidence and origin.

## Data flow

```mermaid
flowchart LR
  FORM[Manual form] --> TX[Canonical Transaction]
  CHAT[Assistant record_transaction] --> TX
  EMAIL[Email extraction/review] --> TX
  STMT[Statement import] --> TX
  FORM --> SRC[TransactionSource]
  CHAT --> SRC
  EMAIL --> SRC
  STMT --> SRC
  SRC --> MATCH[TransactionMatch when reconciled]
  TX --> REPORT[Balances, dashboard, card cycles, recurring]
  TX --> TOOLS[User-scoped assistant SQL tools]
```

The source row retains type, external reference, source text or extracted fields, timestamp, confidence, and optional statement/raw-email IDs. `(user_id, source_type, external_ref)` makes ingestion idempotent. The same event arriving in email and statement can therefore retain both sources without doubling ledger totals.

## Accounts, balances, and cards

`FinancialAccount` represents bank, cash, wallet, and credit-card accounts. `CreditCard` extends a credit-card account with network, last four digits, credit limit, statement day, due day, and grace period. A full PAN or CVV is not stored.

`GET /accounts/summary` reports bank/cash/wallet balances as liquid assets and credit card balances as liabilities. A card account's balance is the amount owed. Available credit is based on the configured limit and outstanding debt. The application does not silently combine different currencies.

`balance_as_of` is the balance anchor. Account transaction creation/update code decides whether a transaction changes the current balance based on that anchor, with an explicit override available in selected workflows. A newer authoritative statement closing balance can replace the snapshot. Card-cycle summaries use the configured statement day, clamp invalid calendar days to the month length, calculate a current cycle and due date, and summarize card transactions/statement amounts.

## Transaction representation

`Transaction` requires a positive amount; sign is represented by `direction` (`debit` or `credit`). `kind` distinguishes `expense`, `income`, `refund`, `transfer`, and `card_payment`; `status` tracks `pending`, `posted`, or `reconciled`. Merchant, description, category/subcategory, payment method, notes, and timestamps provide searchable context.

Income/expense analytics use both direction and kind. Internal transfers and card payments are excluded from purchase spending. A card bill payment is a cash movement from bank to card liability, not a new purchase. Refunds remain explicit credits and can be linked to their originating purchase.

## Transaction lifecycle and intelligence

### Normalization

`TransactionNormalizationService` parses noisy bank/UPI/card narration into cleaner descriptions, merchant hints, reference numbers, date/currency/payment method, and inferred transaction kind. Preview endpoints do not mutate the ledger. Applying normalization preserves the original narration in notes for provenance.

### Merchant identity

`Merchant` is the canonical identity; `MerchantAlias` stores observed spellings. `MerchantService` resolves aliases and similarity candidates, can create a merchant, and tracks usage. Confirmed category overrides can update merchant defaults so future rows benefit from the correction. Merging a duplicate merchant moves its aliases/transaction references to the chosen identity.

### Categories

`TransactionCategorizationService` uses transaction kind and deterministic narration/category rules first, merchant category defaults next, and optional Groq classification for uncertain cases when enabled. It returns category, subcategory, confidence, and provenance. Batch categorization targets uncategorized transactions and should not overwrite an existing manual category. The `/categories/classify` path is a preview; category override is the explicit write path.

### Matching and reconciliation

`TransactionMatchService` scores candidate pairs using compatible account, amount, date window, merchant, reference, direction, and payment method signals. High-confidence matches can be confirmed by a supported automatic path; uncertain matches remain suggested for review. Operators can scan duplicates, refunds, or pending-to-settled transactions and inspect `/transaction-matches/review-queue`.

Confirming a match links evidence/provenance and updates reconciliation state. Rejecting a suggestion keeps the rows separate. A statement row can correct a matched transaction's amount/date and attaches a statement source plus a confirmed match. Exact external references prevent importing the same statement line twice.

### Transfers and card settlements

`TransferService` creates a `Transfer` plus paired canonical outgoing/incoming transactions. Transfer type determines whether the pair is a self-transfer, card bill payment, cash withdrawal, or deposit. Reversal creates compensating entries rather than rewriting the original transfer. Since `transfer` and `card_payment` kinds are excluded from expense summaries, paired amounts do not inflate spending.

### Recurring detection and forecasting

`ScheduledSpend` represents an inferred/manual recurring item: name, category, expected amount, frequency, next due date, active state, and optional account. Detection groups normalized merchants, evaluates cadence and amount stability over transaction history, and can persist/update patterns. Forecast logic projects recurring events through the requested horizon and groups expected inflows, outflows, and net cashflow. Forecast quality depends on the completeness and correctness of transaction history and rule dates.

## Assistant-entered transactions and statement authority

The assistant's `record_transaction` tool creates a `manual_nl` source. Manual form creation uses `manual_form`. This distinction lets a complete statement import target only assistant-entered provisional records for the same account and statement period when no statement row represents them. Transactions already backed by a statement source and manual form entries are excluded. Period boundaries must both exist for this cleanup.

## Main implementation locations

- Models: [`app/models/transaction.py`](../app/models/transaction.py), [`transaction_source.py`](../app/models/transaction_source.py), [`transaction_match.py`](../app/models/transaction_match.py), [`financial_account.py`](../app/models/financial_account.py), [`credit_card.py`](../app/models/credit_card.py), [`transfer.py`](../app/models/transfer.py), [`merchant.py`](../app/models/merchant.py), [`scheduled_spend.py`](../app/models/scheduled_spend.py)
- Services: [`transaction_service.py`](../app/services/transaction_service.py), [`transaction_normalization_service.py`](../app/services/transaction_normalization_service.py), [`transaction_categorization_service.py`](../app/services/transaction_categorization_service.py), [`transaction_match_service.py`](../app/services/transaction_match_service.py), [`scheduled_spend_service.py`](../app/services/scheduled_spend_service.py)
- API: `/accounts`, `/credit-cards`, `/transactions`, `/merchants`, `/categories`, `/transfers`, `/transaction-matches`, and `/recurring`

For complete relationships see [Domain model](domain-model.md); for statement-specific writes see [Statement import](STATEMENT_IMPORT_GUIDE.md).
