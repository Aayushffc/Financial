# FinSight

FinSight is a personal finance workspace for bringing everyday money information together. It helps a person understand what they own, what they owe, where their money goes, and which recurring commitments are coming up. It combines a clear transaction ledger with bank and credit card statements, optional Gmail evidence, searchable financial documents, and an AI assistant that can answer questions using the information stored in the app.

This document explains the product in plain language. It is intended for users, reviewers, and anyone who wants to understand what the project is for without first reading the source code.

## The problem FinSight addresses

Financial information tends to be scattered across bank accounts, credit cards, email alerts, PDF statements, and personal notes. That makes basic questions harder than they should be: how much was spent last month, which card has the largest balance, which bill is due soon, or what a statement says about a fee.

FinSight gives those records a shared home. It organizes activity into a ledger, keeps evidence about where information came from, and provides views and search tools for making that information easier to review. It is designed to help with visibility and record keeping; it does not move money or replace a bank, card issuer, accountant, or financial adviser.

## What people can do

- **See a financial overview.** Review account balances, spending and income trends, category totals, and recent activity in one place.
- **Keep a transaction ledger.** View, search, categorize, correct, and record transactions. Entries can come from a person, an assistant request, email processing, or an imported statement.
- **Track accounts and cards.** Keep bank, cash, wallet, and credit card accounts distinct. Card debt and available credit are presented separately from money held in bank and cash accounts.
- **Import statements.** Read supported CSV and text-based PDF statements, including credit card statements. Review detected rows, account details, dates, and totals before importing them.
- **Bring in selected email evidence.** With Gmail connected, FinSight can read financial messages and attachments to find useful records. It does not send email or change the mailbox.
- **Review uncertain records.** Inspect extracted items and possible transaction matches before accepting them into the ledger.
- **Follow recurring commitments.** Create or detect subscriptions, bills, rent, EMIs, and other repeating activity, then view expected dates and amounts. A forecast is a reminder or estimate; it does not schedule a payment.
- **Search financial documents.** Ask questions about text in statements and notices, such as fee descriptions or payment terms, and review the cited document evidence.
- **Ask the AI assistant.** Ask about ledger data, card details, recurring items, or indexed documents. The assistant may request clarification when a question could refer to more than one account or period. It can also record a transaction when explicitly asked and when the necessary details are available.

## How information becomes useful

FinSight keeps a central ledger of transactions and preserves source records that explain how a transaction was learned. A statement row and an earlier email alert may refer to the same purchase; the app can connect those pieces of evidence to one ledger transaction instead of treating them as two purchases.

An imported statement is reviewed before it changes the ledger. The statement preview is a preparation step: it identifies rows and possible matches, and gives the user a chance to confirm the account and select which rows to include. Approving and importing queues the confirmed work. Once it completes, statement amounts and dates are treated as the authoritative record for matched statement lines. Depending on the selected options and available statement details, the import can also update an account balance and make statement text searchable.

When a statement includes a clear account and period, assistant-recorded transactions for that same account and period that do not appear on the statement can be removed as provisional notes. Manually entered transactions are not removed by this statement cleanup. Review the selected account and statement dates carefully before importing.

The AI assistant uses two kinds of information for different jobs:

- Ledger questions such as balances, spending totals, and card utilization use structured financial records so calculations can be checked.
- Wording questions about fees, terms, and notices search document text and can show the passages used in an answer.

The assistant should not treat a missing record as proof that an event did not happen. Answers depend on the data that has been imported, the selected period, and the available account details. Review the underlying transactions and cited documents when a result matters.

## Accuracy and review

FinSight is most useful when its source records are current and correctly assigned. A missing statement, an incomplete email sync, a misidentified account, or an unreviewed candidate can make totals incomplete. Category suggestions and merchant names are conveniences and may need correction. Recurring forecasts depend on enough consistent history and are not guaranteed future charges.

The app distinguishes money direction from transaction meaning. For example, a card purchase is a debit and an expense, while paying the card bill is a debit from a bank account but a settlement rather than a new purchase. Keeping these ideas separate helps prevent double-counting in spending summaries.

## Privacy and connected services

Financial records are associated with the signed-in account. Gmail access is optional and uses a read-only connection when configured. Uploaded statements can contain sensitive details, so only import files that belong to the account and use care on shared devices. Browser drafts may be kept locally so an in-progress statement job can be resumed; signing out and clearing browser data is recommended on a shared computer.

Some features depend on external services configured by the project owner, such as Google for Gmail access or AI providers for language and document-embedding features. If those services are unavailable, some workflows may be limited while core ledger and manual statement features remain available.

## What FinSight does not do

- It does not initiate bank transfers, card payments, or purchases.
- It does not make an imported statement unnecessary; the user should review the statement and resulting transactions.
- It does not promise that AI-generated classifications or explanations are error-free.
- It does not provide professional tax, legal, investment, or debt advice.
- It does not silently convert amounts between currencies when calculating totals.

## Project map

The product is made of two applications that work together:

- [`Financial/`](Financial/README.md) contains the service that stores financial information and performs imports, calculations, document search, and assistant workflows.
- [`Finance_FE/`](Finance_FE/README.md) contains the web application people use to sign in, review information, and run those workflows.

The [backend documentation hub](Financial/docs/README.md) and [frontend documentation hub](Finance_FE/docs/README.md) explain the implementation for contributors. The backend also has a short [project and service overview](Financial/docs/PROJECT_OVERVIEW.md).

## Self-hosting with Docker

To run the full stack locally or on a self-hosted server (PostgreSQL + pgvector, Alembic migrations, FastAPI API, background worker, and Next.js frontend), see the [Docker & `.env` Setup Guide](DOCKER_AND_ENV_SETUP.md) and root [`docker-compose.yml`](docker-compose.yml).
