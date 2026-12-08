"""Pydantic schemas for the Phase 6 Financial Dashboard & Observations API."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.models.financial_account import AccountType
from app.models.financial_document import DocumentIndexingStatus, FinancialDocumentType
from app.schemas.account import AccountBalanceSummaryResponse
from app.schemas.scheduled_spend import ExpectedRecurringTransaction
from app.schemas.transaction import TransactionResponse


class MonthlyCashflowPoint(BaseModel):
    """Single monthly cashflow bar/trend data point computed from SQL ledger."""

    month_key: str
    month_label: str
    currency: str
    income: Decimal
    expenses: Decimal
    refunds: Decimal
    net_cashflow: Decimal


class CategorySpendItem(BaseModel):
    """Spending total and percentage share for a single category."""

    currency: str
    category: str
    total_amount: Decimal
    share_percent: Decimal
    transaction_count: int


class TopMerchantItem(BaseModel):
    """Top merchant expenditure summary."""

    currency: str
    merchant_name: str
    total_amount: Decimal
    transaction_count: int


class AccountDistributionItem(BaseModel):
    """Account balance summary item for asset/liability distribution charts."""

    id: uuid.UUID
    name: str
    account_type: AccountType
    institution: str | None = None
    currency: str
    current_balance: Decimal


class DashboardSyncStatusItem(BaseModel):
    """Synchronization status summary for connected Gmail accounts."""

    connection_id: uuid.UUID
    provider: str
    account_email: str | None = None
    connection_status: str
    last_synced_at: datetime | None = None
    latest_job_status: str | None = None
    latest_job_fetched: int | None = None


class DashboardDocumentSummary(BaseModel):
    """Recent processed document preview shown on the dashboard."""

    id: uuid.UUID
    title: str
    document_type: FinancialDocumentType
    document_date: datetime | None = None
    indexing_status: DocumentIndexingStatus
    chunk_count: int


class DashboardObservation(BaseModel):
    """Backend-verified financial observation derived from actual ledger metrics."""

    id: str
    severity: Literal["info", "positive", "warning"]
    title: str
    detail: str
    source: str


class DashboardOverviewResponse(BaseModel):
    """Aggregated Financial Dashboard payload computed exclusively in FastAPI."""

    as_of: datetime
    primary_currency: str
    balance_summary: AccountBalanceSummaryResponse
    monthly_income: Decimal
    monthly_expenses: Decimal
    monthly_refunds: Decimal
    net_cashflow: Decimal
    previous_month_expenses: Decimal
    expense_change_percent: Decimal | None = None
    monthly_cashflow_series: list[MonthlyCashflowPoint] = Field(default_factory=list)
    spending_by_category: list[CategorySpendItem] = Field(default_factory=list)
    top_merchants: list[TopMerchantItem] = Field(default_factory=list)
    balance_distribution: list[AccountDistributionItem] = Field(default_factory=list)
    upcoming_payments: list[ExpectedRecurringTransaction] = Field(default_factory=list)
    recent_transactions: list[TransactionResponse] = Field(default_factory=list)
    recent_documents: list[DashboardDocumentSummary] = Field(default_factory=list)
    sync_status: list[DashboardSyncStatusItem] = Field(default_factory=list)
    observations: list[DashboardObservation] = Field(default_factory=list)
