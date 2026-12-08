"""Pydantic schemas for the Phase 5 Batch 4 Financial AI Tool Layer."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.models.financial_document import FinancialDocumentType
from app.models.scheduled_spend import RecurrenceFrequency, RecurringPatternKind
from app.models.statement import StatementProcessingStatus, StatementType
from app.models.transaction import (
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)


class GetAccountBalancesInput(BaseModel):
    """Fetch user financial accounts plus liquid-vs-liability net balance summary."""

    active_only: bool = Field(
        default=True,
        description="When true, return only active accounts in the summary.",
    )


class GetCreditCardsSummaryInput(BaseModel):
    """Fetch credit cards, utilization ratios, limits, billing cycles, and due dates."""

    card_id: uuid.UUID | None = Field(
        default=None,
        description="Optional credit card UUID. Omit to summarize all active credit cards.",
    )
    active_only: bool = Field(default=True, description="Filter to active credit cards.")
    as_of: date | None = Field(
        default=None,
        description="Optional reference date for billing-cycle window calculation.",
    )


class GetSpendingSummaryInput(BaseModel):
    """Compute SQL-backed expenses, refunds, income, category breakdown, and top merchants."""

    start_at: datetime | None = Field(
        default=None,
        description="Inclusive UTC start timestamp. Defaults to start of current UTC month.",
    )
    end_at: datetime | None = Field(
        default=None,
        description="Inclusive UTC end timestamp. Defaults to current UTC timestamp.",
    )
    category: str | None = Field(
        default=None,
        max_length=80,
        description="Optional category filter (e.g. 'Food and dining', 'Groceries', 'food').",
    )
    merchant_query: str | None = Field(
        default=None,
        max_length=120,
        description="Optional case-insensitive merchant/description filter.",
    )
    account_id: uuid.UUID | None = Field(
        default=None,
        description="Optional account UUID scope.",
    )

    @model_validator(mode="after")
    def validate_dates(self) -> "GetSpendingSummaryInput":
        """Ensure start_at is not later than end_at."""
        if self.start_at is not None and self.end_at is not None and self.start_at > self.end_at:
            raise ValueError("start_at must be <= end_at")
        return self


class CompareSpendingPeriodsInput(BaseModel):
    """Compare SQL-backed spending across two time periods (e.g. last month vs prior month)."""

    current_start: datetime | None = Field(
        default=None,
        description="Current period start (UTC). Defaults to last completed calendar month.",
    )
    current_end: datetime | None = Field(
        default=None,
        description="Current period end (UTC). Defaults to end of last completed calendar month.",
    )
    previous_start: datetime | None = Field(
        default=None,
        description="Comparison baseline start (UTC). Defaults to month before last.",
    )
    previous_end: datetime | None = Field(
        default=None,
        description="Comparison baseline end (UTC). Defaults to end of month before last.",
    )
    category: str | None = Field(
        default=None,
        max_length=80,
        description="Optional category filter (e.g. 'Food and dining', 'food', 'Groceries').",
    )
    merchant_query: str | None = Field(
        default=None,
        max_length=120,
        description="Optional merchant or description filter.",
    )
    account_id: uuid.UUID | None = Field(
        default=None,
        description="Optional financial account UUID scope.",
    )


class SearchTransactionsInput(BaseModel):
    """Search structured canonical ledger transactions with bounded pagination."""

    account_id: uuid.UUID | None = None
    kind: TransactionKind | None = None
    direction: TransactionDirection | None = None
    category: str | None = Field(default=None, max_length=80)
    merchant_query: str | None = Field(default=None, max_length=120)
    status: TransactionStatus | None = None
    min_amount: Decimal | None = Field(default=None, ge=Decimal("0"))
    max_amount: Decimal | None = Field(default=None, ge=Decimal("0"))
    start_at: datetime | None = None
    end_at: datetime | None = None
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0)


class GetRecurringAndUpcomingInput(BaseModel):
    """Inspect recurring subscriptions/EMIs/salary rules and forecast upcoming cashflows."""

    pattern_kind: RecurringPatternKind | None = None
    frequency: RecurrenceFrequency | None = None
    horizon_days: int = Field(default=30, ge=1, le=180)
    as_of: date | None = None
    active_only: bool = True


class GetReconciliationStatusInput(BaseModel):
    """Inspect bank/card statements, reconciliation health, and uncertain match review queue."""

    statement_id: uuid.UUID | None = Field(
        default=None,
        description="Optional statement UUID to run balance reconciliation check on.",
    )
    statement_type: StatementType | None = None
    processing_status: StatementProcessingStatus | None = None
    include_review_queue: bool = True
    limit: int = Field(default=20, ge=1, le=50)


class ListMerchantsInput(BaseModel):
    """List normalized merchants and category mappings."""

    search: str | None = Field(default=None, max_length=120)
    limit: int = Field(default=25, ge=1, le=50)


class SearchFinancialDocumentsInput(BaseModel):
    """Search unstructured bank statements, card statements, receipts, and notices via RAG."""

    question: str = Field(min_length=1, max_length=1000)
    mode: Literal["hybrid", "semantic", "keyword"] = "hybrid"
    top_k: int = Field(default=5, ge=1, le=12)
    document_types: list[FinancialDocumentType] | None = None
    section_types: list[str] | None = None
    account_id: uuid.UUID | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None


class ToolDefinitionSummary(BaseModel):
    """Metadata and JSON schema describing one read-only AI financial tool."""

    name: str
    description: str
    data_source: Literal["sql_ledger", "document_rag"]
    read_only: bool = True
    parameters_schema: dict[str, Any]


class ToolCatalogResponse(BaseModel):
    """Catalog of AI financial tools exposed to agents and MCP."""

    total: int
    tools: list[ToolDefinitionSummary]


class ToolInvokeRequest(BaseModel):
    """Authenticated request to execute one registered read-only AI tool."""

    tool_name: str = Field(min_length=1, max_length=100)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolInvocationResult(BaseModel):
    """Standardized, tenant-isolated, read-only output returned by any financial AI tool."""

    tool_name: str
    data_source: Literal["sql_ledger", "document_rag"]
    read_only: bool = True
    executed_at: datetime
    source_summary: str
    warnings: list[str] = Field(default_factory=list)
    data: dict[str, Any]
