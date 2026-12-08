"""Safe, read-only, tenant-isolated Financial AI Tool Registry and Executor."""

import calendar
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError, NotFoundError
from app.models.user import User
from app.modules.ai_tools.schemas import (
    CompareSpendingPeriodsInput,
    GetAccountBalancesInput,
    GetCreditCardsSummaryInput,
    GetReconciliationStatusInput,
    GetRecurringAndUpcomingInput,
    GetSpendingSummaryInput,
    ListMerchantsInput,
    SearchFinancialDocumentsInput,
    SearchTransactionsInput,
    ToolCatalogResponse,
    ToolDefinitionSummary,
    ToolInvocationResult,
)
from app.modules.rag.schemas import DocumentQueryRequest
from app.modules.rag.service import FinancialRagService
from app.repositories.transaction_repository import TransactionRepository
from app.services.account_service import AccountService
from app.services.credit_card_service import CreditCardService
from app.services.merchant_service import MerchantService
from app.services.scheduled_spend_service import ScheduledSpendService
from app.services.statement_service import StatementService
from app.services.transaction_match_service import TransactionMatchService
from app.services.transaction_service import TransactionService

_CATEGORY_SYNONYMS: dict[str, str] = {
    "food": "Food and dining",
    "dining": "Food and dining",
    "restaurants": "Food and dining",
    "groceries": "Groceries",
    "grocery": "Groceries",
    "shopping": "Shopping",
    "transport": "Transportation",
    "transportation": "Transportation",
    "travel": "Transportation",
    "commute": "Transportation",
    "rent": "Rent and utilities",
    "utilities": "Rent and utilities",
    "bills": "Rent and utilities",
    "entertainment": "Entertainment",
    "health": "Healthcare",
    "healthcare": "Healthcare",
    "medical": "Healthcare",
    "salary": "Salary and income",
    "income": "Salary and income",
    "transfers": "Transfers",
    "transfer": "Transfers",
}


def resolve_category_filter(category: str | None) -> str | None:
    """Normalize friendly category terms (e.g. 'food') to canonical taxonomy names."""
    if category is None:
        return None
    cleaned = category.strip()
    if not cleaned:
        return None
    return _CATEGORY_SYNONYMS.get(cleaned.lower(), cleaned)


def _month_bounds(year: int, month: int) -> tuple[datetime, datetime]:
    """Return inclusive UTC [start, end] timestamps for a calendar month."""
    last_day = calendar.monthrange(year, month)[1]
    start = datetime(year, month, 1, 0, 0, 0, tzinfo=UTC)
    end = datetime.combine(
        datetime(year, month, last_day, tzinfo=UTC).date(),
        time(23, 59, 59, 999999),
        tzinfo=UTC,
    )
    return start, end


def _shift_year_month(year: int, month: int, delta: int) -> tuple[int, int]:
    zero_based = (year * 12 + (month - 1)) + delta
    new_year, new_month_zero = divmod(zero_based, 12)
    return new_year, new_month_zero + 1


def _default_comparison_windows(
    now: datetime,
) -> tuple[tuple[datetime, datetime], tuple[datetime, datetime]]:
    """Default comparison to last full calendar month vs the month immediately before it."""
    curr_year, curr_month = _shift_year_month(now.year, now.month, -1)
    prev_year, prev_month = _shift_year_month(now.year, now.month, -2)
    return _month_bounds(curr_year, curr_month), _month_bounds(prev_year, prev_month)


def _serialize_summary_payload(raw: dict[str, object]) -> dict[str, Any]:
    """Convert Decimal values in repository aggregation results into JSON-safe strings."""
    by_currency: list[dict[str, Any]] = []
    currency_items = raw.get("by_currency")
    if isinstance(currency_items, list):
        for entry in currency_items:
            if isinstance(entry, dict):
                by_currency.append(
                    {
                        "currency": str(entry["currency"]),
                        "gross_expense": str(entry["gross_expense"]),
                        "refund_total": str(entry["refund_total"]),
                        "net_expense": str(entry["net_expense"]),
                        "income_total": str(entry["income_total"]),
                        "transaction_count": int(entry["transaction_count"]),
                    }
                )

    by_category: list[dict[str, Any]] = []
    cat_items = raw.get("by_category")
    if isinstance(cat_items, list):
        for entry in cat_items:
            if isinstance(entry, dict):
                by_category.append(
                    {
                        "currency": str(entry["currency"]),
                        "category": str(entry["category"]),
                        "total_amount": str(entry["total_amount"]),
                        "transaction_count": int(entry["transaction_count"]),
                    }
                )

    top_merchants: list[dict[str, Any]] = []
    merch_items = raw.get("top_merchants")
    if isinstance(merch_items, list):
        for entry in merch_items:
            if isinstance(entry, dict):
                top_merchants.append(
                    {
                        "currency": str(entry["currency"]),
                        "merchant_name": str(entry["merchant_name"]),
                        "total_amount": str(entry["total_amount"]),
                        "transaction_count": int(entry["transaction_count"]),
                    }
                )

    return {
        "by_currency": by_currency,
        "by_category": by_category,
        "top_merchants": top_merchants,
    }


ToolHandler = Callable[[User, AsyncSession, BaseModel], Awaitable[ToolInvocationResult]]


@dataclass(frozen=True, slots=True)
class FinancialToolSpec:
    """Registered read-only financial tool descriptor and typed execution handler."""

    name: str
    description: str
    data_source: Literal["sql_ledger", "document_rag"]
    args_model: type[BaseModel]
    handler: ToolHandler


async def _handle_get_account_balances(
    user: User,
    session: AsyncSession,
    args: BaseModel,
) -> ToolInvocationResult:
    assert isinstance(args, GetAccountBalancesInput)
    svc = AccountService(session)
    accounts = await svc.list_accounts(user, active_only=args.active_only)
    summary = await svc.get_balance_summary(user)
    return ToolInvocationResult(
        tool_name="get_account_balances",
        data_source="sql_ledger",
        executed_at=datetime.now(UTC),
        source_summary=f"PostgreSQL structured accounts ({accounts.total} accounts)",
        data={
            "summary": summary.model_dump(mode="json"),
            "accounts": accounts.model_dump(mode="json")["items"],
        },
    )


async def _handle_get_credit_cards_summary(
    user: User,
    session: AsyncSession,
    args: BaseModel,
) -> ToolInvocationResult:
    assert isinstance(args, GetCreditCardsSummaryInput)
    svc = CreditCardService(session)
    if args.card_id is not None:
        cycle = await svc.get_cycle_summary(user, args.card_id, as_of=args.as_of)
        return ToolInvocationResult(
            tool_name="get_credit_cards_summary",
            data_source="sql_ledger",
            executed_at=datetime.now(UTC),
            source_summary="PostgreSQL credit card ledger (1 card cycle summary)",
            data={"cards": [cycle.model_dump(mode="json")]},
        )

    cards = await svc.list_credit_cards(user, active_only=args.active_only)
    cycles: list[dict[str, Any]] = []
    for card in cards.items:
        summary = await svc.get_cycle_summary(user, card.id, as_of=args.as_of)
        cycles.append(summary.model_dump(mode="json"))
    return ToolInvocationResult(
        tool_name="get_credit_cards_summary",
        data_source="sql_ledger",
        executed_at=datetime.now(UTC),
        source_summary=f"PostgreSQL credit card ledger ({len(cycles)} cards)",
        data={"total_cards": len(cycles), "cards": cycles},
    )


async def _handle_get_spending_summary(
    user: User,
    session: AsyncSession,
    args: BaseModel,
) -> ToolInvocationResult:
    assert isinstance(args, GetSpendingSummaryInput)
    now = datetime.now(UTC)
    start_at = args.start_at or datetime(now.year, now.month, 1, 0, 0, 0, tzinfo=UTC)
    end_at = args.end_at or now
    resolved_category = resolve_category_filter(args.category)

    tx_repo = TransactionRepository(session)
    raw = await tx_repo.summarize_spending(
        user.id,
        start_at=start_at,
        end_at=end_at,
        account_id=args.account_id,
        category=resolved_category,
        merchant_query=args.merchant_query,
    )
    payload = _serialize_summary_payload(raw)
    currencies = [item["currency"] for item in payload["by_currency"]]
    warnings: list[str] = []
    if len(currencies) > 1:
        warnings.append(
            f"Transactions span multiple currencies ({', '.join(currencies)}); "
            "compare totals per currency rather than summing across currencies."
        )
    tx_count = sum(item["transaction_count"] for item in payload["by_currency"])
    return ToolInvocationResult(
        tool_name="get_spending_summary",
        data_source="sql_ledger",
        executed_at=now,
        source_summary=f"PostgreSQL canonical ledger ({tx_count} transactions aggregated)",
        warnings=warnings,
        data={
            "window": {
                "start_at": start_at.isoformat(),
                "end_at": end_at.isoformat(),
                "category_filter": resolved_category,
                "merchant_filter": args.merchant_query,
                "account_id": str(args.account_id) if args.account_id else None,
            },
            **payload,
        },
    )


async def _handle_compare_spending_periods(
    user: User,
    session: AsyncSession,
    args: BaseModel,
) -> ToolInvocationResult:
    assert isinstance(args, CompareSpendingPeriodsInput)
    now = datetime.now(UTC)
    default_curr, default_prev = _default_comparison_windows(now)
    curr_start = args.current_start or default_curr[0]
    curr_end = args.current_end or default_curr[1]
    prev_start = args.previous_start or default_prev[0]
    prev_end = args.previous_end or default_prev[1]
    resolved_category = resolve_category_filter(args.category)

    if curr_start > curr_end or prev_start > prev_end:
        raise DomainValidationError("Period start timestamp must not exceed end timestamp.")

    tx_repo = TransactionRepository(session)
    curr_raw = await tx_repo.summarize_spending(
        user.id,
        start_at=curr_start,
        end_at=curr_end,
        account_id=args.account_id,
        category=resolved_category,
        merchant_query=args.merchant_query,
    )
    prev_raw = await tx_repo.summarize_spending(
        user.id,
        start_at=prev_start,
        end_at=prev_end,
        account_id=args.account_id,
        category=resolved_category,
        merchant_query=args.merchant_query,
    )

    curr_data = _serialize_summary_payload(curr_raw)
    prev_data = _serialize_summary_payload(prev_raw)

    curr_map = {row["currency"]: Decimal(row["gross_expense"]) for row in curr_data["by_currency"]}
    prev_map = {row["currency"]: Decimal(row["gross_expense"]) for row in prev_data["by_currency"]}
    all_currencies = sorted(set(curr_map.keys()) | set(prev_map.keys()))

    comparisons: list[dict[str, Any]] = []
    for currency in all_currencies:
        curr_val = curr_map.get(currency, Decimal("0.00"))
        prev_val = prev_map.get(currency, Decimal("0.00"))
        delta = curr_val - prev_val
        delta_pct: str | None = None
        if prev_val > Decimal("0.00"):
            pct = ((delta / prev_val) * Decimal("100")).quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            )
            delta_pct = str(pct)
        comparisons.append(
            {
                "currency": currency,
                "current_gross_expense": str(curr_val),
                "previous_gross_expense": str(prev_val),
                "delta_amount": str(delta),
                "delta_percent": delta_pct,
                "spent_more": delta > Decimal("0.00"),
                "spent_less": delta < Decimal("0.00"),
            }
        )

    warnings: list[str] = []
    if len(all_currencies) > 1:
        warnings.append(
            f"Multiple currencies present ({', '.join(all_currencies)}); "
            "review each currency comparison separately."
        )

    return ToolInvocationResult(
        tool_name="compare_spending_periods",
        data_source="sql_ledger",
        executed_at=now,
        source_summary="PostgreSQL canonical ledger two-period spend comparison",
        warnings=warnings,
        data={
            "filters": {
                "category_filter": resolved_category,
                "merchant_filter": args.merchant_query,
                "account_id": str(args.account_id) if args.account_id else None,
            },
            "current_period": {
                "start_at": curr_start.isoformat(),
                "end_at": curr_end.isoformat(),
                **curr_data,
            },
            "previous_period": {
                "start_at": prev_start.isoformat(),
                "end_at": prev_end.isoformat(),
                **prev_data,
            },
            "comparisons_by_currency": comparisons,
        },
    )


async def _handle_search_transactions(
    user: User,
    session: AsyncSession,
    args: BaseModel,
) -> ToolInvocationResult:
    assert isinstance(args, SearchTransactionsInput)
    resolved_category = resolve_category_filter(args.category)
    tx_svc = TransactionService(session)
    rows, total = await tx_svc.tx_repo.list_by_user(
        user.id,
        account_id=args.account_id,
        kind=args.kind,
        direction=args.direction,
        category=resolved_category,
        merchant_query=args.merchant_query,
        status=args.status,
        min_amount=args.min_amount,
        max_amount=args.max_amount,
        start_at=args.start_at,
        end_at=args.end_at,
        limit=args.limit,
        offset=args.offset,
    )
    items = [
        {
            "id": str(tx.id),
            "account_id": str(tx.account_id),
            "occurred_at": tx.occurred_at.isoformat(),
            "direction": tx.direction.value,
            "kind": tx.kind.value,
            "amount": str(tx.amount),
            "currency": tx.currency,
            "merchant_name": tx.merchant_name,
            "description": tx.description,
            "category": tx.category,
            "subcategory": tx.subcategory,
            "payment_method": tx.payment_method.value,
            "status": tx.status.value,
        }
        for tx in rows
    ]
    return ToolInvocationResult(
        tool_name="search_transactions",
        data_source="sql_ledger",
        executed_at=datetime.now(UTC),
        source_summary=f"PostgreSQL canonical transactions ({len(items)} of {total} matched)",
        data={"total": total, "limit": args.limit, "offset": args.offset, "transactions": items},
    )


async def _handle_get_recurring_and_upcoming(
    user: User,
    session: AsyncSession,
    args: BaseModel,
) -> ToolInvocationResult:
    assert isinstance(args, GetRecurringAndUpcomingInput)
    svc = ScheduledSpendService(session)
    rules = await svc.list_rules(
        user,
        pattern_kind=args.pattern_kind,
        frequency=args.frequency,
        active_only=args.active_only,
        limit=100,
        offset=0,
    )
    forecast = await svc.forecast_upcoming(
        user,
        horizon_days=args.horizon_days,
        as_of=args.as_of,
    )
    return ToolInvocationResult(
        tool_name="get_recurring_and_upcoming",
        data_source="sql_ledger",
        executed_at=datetime.now(UTC),
        source_summary=(
            f"PostgreSQL recurring rules ({rules.total} rules, "
            f"{len(forecast.items)} upcoming in {args.horizon_days} days)"
        ),
        data={
            "rules": rules.model_dump(mode="json")["items"],
            "forecast": forecast.model_dump(mode="json"),
        },
    )


async def _handle_get_reconciliation_status(
    user: User,
    session: AsyncSession,
    args: BaseModel,
) -> ToolInvocationResult:
    assert isinstance(args, GetReconciliationStatusInput)
    stmt_svc = StatementService(session)
    statements = await stmt_svc.list_statements(
        user,
        statement_type=args.statement_type,
        processing_status=args.processing_status,
        limit=args.limit,
        offset=0,
    )
    reconciled_detail: dict[str, Any] | None = None
    if args.statement_id is not None:
        reconciled = await stmt_svc.reconcile_statement(user, args.statement_id)
        reconciled_detail = reconciled.model_dump(mode="json")

    review_queue_data: dict[str, Any] | None = None
    if args.include_review_queue:
        match_svc = TransactionMatchService(session)
        queue = await match_svc.get_review_queue(user, limit=args.limit, offset=0)
        review_queue_data = queue.model_dump(mode="json")

    return ToolInvocationResult(
        tool_name="get_reconciliation_and_review_status",
        data_source="sql_ledger",
        executed_at=datetime.now(UTC),
        source_summary=(
            f"PostgreSQL statements ({statements.total}) and match review queue"
        ),
        data={
            "statements": statements.model_dump(mode="json")["items"],
            "statement_reconciliation": reconciled_detail,
            "review_queue": review_queue_data,
        },
    )


async def _handle_list_merchants_summary(
    user: User,
    session: AsyncSession,
    args: BaseModel,
) -> ToolInvocationResult:
    assert isinstance(args, ListMerchantsInput)
    svc = MerchantService(session)
    res = await svc.list_merchants(user, search=args.search, limit=args.limit, offset=0)
    return ToolInvocationResult(
        tool_name="list_merchants_summary",
        data_source="sql_ledger",
        executed_at=datetime.now(UTC),
        source_summary=f"PostgreSQL merchant catalog ({res.total} merchants)",
        data=res.model_dump(mode="json"),
    )


async def _handle_search_financial_documents(
    user: User,
    session: AsyncSession,
    args: BaseModel,
) -> ToolInvocationResult:
    assert isinstance(args, SearchFinancialDocumentsInput)
    rag_svc = FinancialRagService(session)
    res = await rag_svc.query_documents(
        user,
        DocumentQueryRequest(
            question=args.question,
            mode=args.mode,
            top_k=args.top_k,
            rerank=True,
            generate_answer=False,
            document_types=args.document_types,
            section_types=args.section_types,
            account_id=args.account_id,
            start_at=args.start_at,
            end_at=args.end_at,
        ),
    )
    return ToolInvocationResult(
        tool_name="search_financial_documents",
        data_source="document_rag",
        executed_at=datetime.now(UTC),
        source_summary=(
            f"Document RAG hybrid search ({len(res.citations)} cited sections)"
        ),
        warnings=[res.evidence_boundary_note],
        data=res.model_dump(mode="json"),
    )


class FinancialToolRegistry:
    """Central registry exposing validated, read-only AI tools over FinSight services."""

    def __init__(self) -> None:
        """Initialize the default read-only financial and RAG tool suite."""
        specs: tuple[FinancialToolSpec, ...] = (
            FinancialToolSpec(
                name="get_account_balances",
                description=(
                    "Get user financial accounts, liquid bank/cash/wallet balances, "
                    "credit card liabilities, available credit, and net position."
                ),
                data_source="sql_ledger",
                args_model=GetAccountBalancesInput,
                handler=_handle_get_account_balances,
            ),
            FinancialToolSpec(
                name="get_credit_cards_summary",
                description=(
                    "Get credit card credit limits, utilization percentage, active billing "
                    "cycle window, cycle spend, statement date, and next payment due date."
                ),
                data_source="sql_ledger",
                args_model=GetCreditCardsSummaryInput,
                handler=_handle_get_credit_cards_summary,
            ),
            FinancialToolSpec(
                name="get_spending_summary",
                description=(
                    "Calculate authoritative SQL spending totals (gross expenses, refunds, "
                    "net spend, income) grouped by currency, category, and top merchants. "
                    "Excludes internal transfers and card bill payments."
                ),
                data_source="sql_ledger",
                args_model=GetSpendingSummaryInput,
                handler=_handle_get_spending_summary,
            ),
            FinancialToolSpec(
                name="compare_spending_periods",
                description=(
                    "Compare authoritative SQL spending between two date ranges (defaults to "
                    "last full calendar month vs the month before), returning absolute and "
                    "percentage change by currency."
                ),
                data_source="sql_ledger",
                args_model=CompareSpendingPeriodsInput,
                handler=_handle_compare_spending_periods,
            ),
            FinancialToolSpec(
                name="search_transactions",
                description=(
                    "List or filter individual canonical transactions by merchant, category, "
                    "kind, direction, amount range, account, and date window."
                ),
                data_source="sql_ledger",
                args_model=SearchTransactionsInput,
                handler=_handle_search_transactions,
            ),
            FinancialToolSpec(
                name="get_recurring_and_upcoming",
                description=(
                    "List recurring subscriptions, rent, salary, EMIs, and utility bills plus "
                    "projected inflows/outflows over an upcoming day horizon."
                ),
                data_source="sql_ledger",
                args_model=GetRecurringAndUpcomingInput,
                handler=_handle_get_recurring_and_upcoming,
            ),
            FinancialToolSpec(
                name="get_reconciliation_and_review_status",
                description=(
                    "Check registered statements, balance reconciliation status, and uncertain "
                    "transaction matches queued for human review."
                ),
                data_source="sql_ledger",
                args_model=GetReconciliationStatusInput,
                handler=_handle_get_reconciliation_status,
            ),
            FinancialToolSpec(
                name="list_merchants_summary",
                description="List normalized merchant identities, aliases, and category mappings.",
                data_source="sql_ledger",
                args_model=ListMerchantsInput,
                handler=_handle_list_merchants_summary,
            ),
            FinancialToolSpec(
                name="search_financial_documents",
                description=(
                    "Search unstructured statements, invoices, receipts, fee schedules, and "
                    "bank notices using hybrid RAG with provenance citations. Use for document "
                    "explanations, not authoritative transaction totals."
                ),
                data_source="document_rag",
                args_model=SearchFinancialDocumentsInput,
                handler=_handle_search_financial_documents,
            ),
        )
        self._specs: dict[str, FinancialToolSpec] = {spec.name: spec for spec in specs}

    def list_definitions(self) -> ToolCatalogResponse:
        """Return metadata and JSON parameter schemas for all registered read-only tools."""
        summaries = [
            ToolDefinitionSummary(
                name=spec.name,
                description=spec.description,
                data_source=spec.data_source,
                read_only=True,
                parameters_schema=spec.args_model.model_json_schema(),
            )
            for spec in self._specs.values()
        ]
        return ToolCatalogResponse(total=len(summaries), tools=summaries)

    def to_openai_tools(self) -> list[dict[str, Any]]:
        """Export OpenAI/Groq-compatible function-calling schemas for LLM agent loops."""
        return [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.args_model.model_json_schema(),
                },
            }
            for spec in self._specs.values()
        ]

    def get_spec(self, tool_name: str) -> FinancialToolSpec:
        """Fetch a registered tool spec or raise NotFoundError."""
        spec = self._specs.get(tool_name)
        if spec is None:
            raise NotFoundError(f"Unknown AI financial tool: {tool_name}")
        return spec

    async def invoke(
        self,
        *,
        user: User,
        session: AsyncSession,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> ToolInvocationResult:
        """Validate arguments and execute a read-only tool scoped strictly to ``user``."""
        spec = self.get_spec(tool_name)
        raw_args = arguments if arguments is not None else {}
        if "user_id" in raw_args:
            raise DomainValidationError(
                "user_id cannot be supplied by AI callers; user scope is bound by auth."
            )
        try:
            parsed = spec.args_model.model_validate(raw_args)
        except ValidationError as exc:
            raise DomainValidationError(
                f"Invalid arguments for tool '{tool_name}'.",
                details={"errors": exc.errors()},
            ) from exc

        return await spec.handler(user, session, parsed)
