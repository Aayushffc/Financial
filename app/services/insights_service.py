"""Dashboard overview and backend-grounded financial observations service."""

import calendar
from datetime import UTC, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.repositories.email_sync_repository import EmailSyncRepository
from app.repositories.financial_connection_repository import FinancialConnectionRepository
from app.repositories.financial_document_repository import FinancialDocumentRepository
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.repositories.transaction_repository import TransactionRepository
from app.schemas.insights import (
    AccountDistributionItem,
    CategorySpendItem,
    DashboardDocumentSummary,
    DashboardObservation,
    DashboardOverviewResponse,
    DashboardSyncStatusItem,
    MonthlyCashflowPoint,
    TopMerchantItem,
)
from app.services.account_service import AccountService
from app.services.credit_card_service import CreditCardService
from app.services.scheduled_spend_service import ScheduledSpendService
from app.services.transaction_service import TransactionService


def _shift_year_month(year: int, month: int, delta: int) -> tuple[int, int]:
    zero_based = (year * 12 + (month - 1)) + delta
    new_year, new_month_zero = divmod(zero_based, 12)
    return new_year, new_month_zero + 1


def _month_window(year: int, month: int) -> tuple[datetime, datetime]:
    last_day = calendar.monthrange(year, month)[1]
    start = datetime(year, month, 1, 0, 0, 0, tzinfo=UTC)
    end = datetime.combine(
        datetime(year, month, last_day, tzinfo=UTC).date(),
        time(23, 59, 59, 999999),
        tzinfo=UTC,
    )
    return start, end


def _as_decimal(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if val is None:
        return Decimal("0.00")
    return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class InsightsService:
    """Computes authoritative SQL-backed dashboard analytics and verified insights."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize dashboard analytics service with session-bound services."""
        self.session = session
        self.account_service = AccountService(session)
        self.card_service = CreditCardService(session)
        self.tx_service = TransactionService(session)
        self.tx_repo = TransactionRepository(session)
        self.doc_repo = FinancialDocumentRepository(session)
        self.scheduled_service = ScheduledSpendService(session)
        self.connection_repo = FinancialConnectionRepository(session)
        self.sync_repo = EmailSyncRepository(session)
        self.job_repo = IngestionJobRepository(session)

    async def get_dashboard_overview(
        self,
        user: User,
        *,
        months: int = 6,
        now: datetime | None = None,
    ) -> DashboardOverviewResponse:
        """Build complete financial overview from structured PostgreSQL services."""
        ref_now = now or datetime.now(UTC)
        primary_currency = user.default_currency

        balance_summary = await self.account_service.get_balance_summary(user)
        accounts_list = await self.account_service.list_accounts(user, active_only=True)
        cards_list = await self.card_service.list_credit_cards(user, active_only=True)

        curr_start, _ = _month_window(ref_now.year, ref_now.month)
        prev_y, prev_m = _shift_year_month(ref_now.year, ref_now.month, -1)
        prev_start, prev_end = _month_window(prev_y, prev_m)

        curr_summary = await self.tx_repo.summarize_spending(
            user.id,
            start_at=curr_start,
            end_at=ref_now,
        )
        prev_summary = await self.tx_repo.summarize_spending(
            user.id,
            start_at=prev_start,
            end_at=prev_end,
        )

        # Pick user's primary currency totals cleanly (fall back to 0.00 if no transactions yet).
        def _currency_totals(raw: dict[str, object]) -> tuple[Decimal, Decimal, Decimal]:
            rows = raw.get("by_currency")
            if not isinstance(rows, list):
                return Decimal("0.00"), Decimal("0.00"), Decimal("0.00")
            matched = [
                r
                for r in rows
                if isinstance(r, dict) and str(r.get("currency")) == primary_currency
            ]
            chosen = (
                matched[0]
                if matched
                else (rows[0] if rows and isinstance(rows[0], dict) else None)
            )
            if not isinstance(chosen, dict):
                return Decimal("0.00"), Decimal("0.00"), Decimal("0.00")
            return (
                _as_decimal(chosen.get("income_total")),
                _as_decimal(chosen.get("gross_expense")),
                _as_decimal(chosen.get("refund_total")),
            )

        monthly_income, monthly_expenses, monthly_refunds = _currency_totals(curr_summary)
        _, previous_expenses, _ = _currency_totals(prev_summary)
        net_cashflow = monthly_income - (monthly_expenses - monthly_refunds)

        expense_change_pct: Decimal | None = None
        if previous_expenses > Decimal("0.00"):
            expense_change_pct = (
                ((monthly_expenses - previous_expenses) / previous_expenses) * Decimal("100")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        series_y, series_m = _shift_year_month(ref_now.year, ref_now.month, -(months - 1))
        series_start, _ = _month_window(series_y, series_m)
        raw_series = await self.tx_repo.monthly_cashflow_series(
            user.id,
            start_at=series_start,
            end_at=ref_now,
        )

        # Index DB monthly rows and emit continuous N-month series for clean charts.
        series_lookup: dict[tuple[str, str], dict[str, Decimal]] = {}
        for row in raw_series:
            ms = row.get("month_start")
            cur = str(row.get("currency") or primary_currency)
            if isinstance(ms, datetime):
                m_key = ms.strftime("%Y-%m")
                series_lookup[(m_key, cur)] = {
                    "income": _as_decimal(row.get("income")),
                    "expenses": _as_decimal(row.get("expenses")),
                    "refunds": _as_decimal(row.get("refunds")),
                }

        cashflow_points: list[MonthlyCashflowPoint] = []
        for offset in range(-(months - 1), 1):
            pt_y, pt_m = _shift_year_month(ref_now.year, ref_now.month, offset)
            m_key = f"{pt_y:04d}-{pt_m:02d}"
            m_label = f"{calendar.month_abbr[pt_m]} {pt_y}"
            vals = series_lookup.get(
                (m_key, primary_currency),
                {
                    "income": Decimal("0.00"),
                    "expenses": Decimal("0.00"),
                    "refunds": Decimal("0.00"),
                },
            )
            net = vals["income"] - (vals["expenses"] - vals["refunds"])
            cashflow_points.append(
                MonthlyCashflowPoint(
                    month_key=m_key,
                    month_label=m_label,
                    currency=primary_currency,
                    income=vals["income"],
                    expenses=vals["expenses"],
                    refunds=vals["refunds"],
                    net_cashflow=net,
                )
            )

        raw_cats = curr_summary.get("by_category")
        cat_rows = raw_cats if isinstance(raw_cats, list) else []
        cat_total_sum = sum(
            (
                _as_decimal(r.get("total_amount"))
                for r in cat_rows
                if isinstance(r, dict) and str(r.get("currency")) == primary_currency
            ),
            Decimal("0.00"),
        )
        spending_by_category: list[CategorySpendItem] = []
        for row in cat_rows:
            if not isinstance(row, dict):
                continue
            amt = _as_decimal(row.get("total_amount"))
            cur = str(row.get("currency") or primary_currency)
            share = (
                ((amt / cat_total_sum) * Decimal("100")).quantize(
                    Decimal("0.01"),
                    rounding=ROUND_HALF_UP,
                )
                if cur == primary_currency and cat_total_sum > Decimal("0.00")
                else Decimal("0.00")
            )
            tx_cnt_raw = row.get("transaction_count")
            tx_cnt = int(tx_cnt_raw) if isinstance(tx_cnt_raw, (int, float)) else 0
            spending_by_category.append(
                CategorySpendItem(
                    currency=cur,
                    category=str(row.get("category") or "Uncategorized"),
                    total_amount=amt,
                    share_percent=share,
                    transaction_count=tx_cnt,
                )
            )

        raw_merchants = curr_summary.get("top_merchants")
        top_merchants: list[TopMerchantItem] = []
        if isinstance(raw_merchants, list):
            for row in raw_merchants[:6]:
                if not isinstance(row, dict):
                    continue
                tx_cnt_raw = row.get("transaction_count")
                tx_cnt = int(tx_cnt_raw) if isinstance(tx_cnt_raw, (int, float)) else 0
                top_merchants.append(
                    TopMerchantItem(
                        currency=str(row.get("currency") or primary_currency),
                        merchant_name=str(row.get("merchant_name") or "Unknown Merchant"),
                        total_amount=_as_decimal(row.get("total_amount")),
                        transaction_count=tx_cnt,
                    )
                )

        balance_distribution = [
            AccountDistributionItem(
                id=acc.id,
                name=acc.name,
                account_type=acc.account_type,
                institution=acc.institution,
                currency=acc.currency,
                current_balance=acc.current_balance,
            )
            for acc in accounts_list.items
        ]

        forecast = await self.scheduled_service.forecast_upcoming(
            user,
            horizon_days=30,
            as_of=ref_now.date(),
        )
        recent_txs = await self.tx_service.list_transactions(user, limit=6, offset=0)
        docs, _ = await self.doc_repo.list_by_user(user.id, limit=4, offset=0)
        recent_docs = [
            DashboardDocumentSummary(
                id=doc.id,
                title=doc.title,
                document_type=doc.document_type,
                document_date=doc.document_date,
                indexing_status=doc.indexing_status,
                chunk_count=doc.chunk_count,
            )
            for doc in docs
        ]

        connections = await self.connection_repo.list_by_user(user.id)
        sync_items: list[DashboardSyncStatusItem] = []
        for conn in connections:
            sync_row = await self.sync_repo.get_by_connection_id(conn.id)
            jobs, _ = await self.job_repo.list_by_user(user.id, connection_id=conn.id, limit=1)
            latest_job = jobs[0] if jobs else None
            sync_items.append(
                DashboardSyncStatusItem(
                    connection_id=conn.id,
                    provider=conn.provider.value,
                    account_email=conn.account_email,
                    connection_status=conn.status.value,
                    last_synced_at=sync_row.last_synced_at if sync_row else conn.last_synced_at,
                    latest_job_status=latest_job.status.value if latest_job else None,
                    latest_job_fetched=latest_job.messages_processed if latest_job else None,
                )
            )

        # Deterministic, backend-verified financial observations.
        observations: list[DashboardObservation] = []
        if expense_change_pct is not None:
            if expense_change_pct > Decimal("10.00"):
                observations.append(
                    DashboardObservation(
                        id="obs_spend_up",
                        severity="warning",
                        title="Monthly spending trending higher",
                        detail=(
                            f"Your {primary_currency} spending is {expense_change_pct}% higher "
                            f"than last month ({monthly_expenses} vs {previous_expenses})."
                        ),
                        source="SQL ledger month-over-month aggregation",
                    )
                )
            elif expense_change_pct < Decimal("-5.00"):
                observations.append(
                    DashboardObservation(
                        id="obs_spend_down",
                        severity="positive",
                        title="Monthly spending is tracking lower",
                        detail=(
                            f"Your {primary_currency} spending is down "
                            f"{abs(expense_change_pct)}% compared to last month."
                        ),
                        source="SQL ledger month-over-month aggregation",
                    )
                )

        if spending_by_category:
            top_cat = spending_by_category[0]
            observations.append(
                DashboardObservation(
                    id="obs_top_category",
                    severity="info",
                    title=f"Top category: {top_cat.category}",
                    detail=(
                        f"{top_cat.category} accounts for {top_cat.currency} "
                        f"{top_cat.total_amount} ({top_cat.share_percent}% of this month's spend)."
                    ),
                    source="Category breakdown",
                )
            )

        upcoming_outflows = [item for item in forecast.items if item.direction.value == "debit"]
        if upcoming_outflows:
            observations.append(
                DashboardObservation(
                    id="obs_upcoming_recurring",
                    severity="info",
                    title=f"{len(upcoming_outflows)} upcoming recurring payments",
                    detail=(
                        f"Scheduled outflows total {primary_currency} "
                        f"{forecast.total_expected_outflows} over the next 30 days."
                    ),
                    source="Recurring cashflow forecast",
                )
            )

        for card in cards_list.items:
            cycle = await self.card_service.get_cycle_summary(user, card.id, as_of=ref_now.date())
            if cycle.utilization_percent >= Decimal("30.00"):
                observations.append(
                    DashboardObservation(
                        id=f"obs_card_util_{card.last_four_digits}",
                        severity="warning",
                        title=(
                            f"Card XX{card.last_four_digits} utilization at "
                            f"{cycle.utilization_percent}%"
                        ),
                        detail=(
                            f"Next payment due date is {cycle.next_due_date.isoformat()} with "
                            f"outstanding balance {cycle.current_outstanding}."
                        ),
                        source="Credit card cycle summary",
                    )
                )

        if not sync_items:
            observations.append(
                DashboardObservation(
                    id="obs_connect_gmail",
                    severity="info",
                    title="Connect Gmail to automate ingestion",
                    detail=(
                        "Connect a Gmail account in Connections & Sync to automatically import "
                        "transaction alerts and statements."
                    ),
                    source="Integration status",
                )
            )

        return DashboardOverviewResponse(
            as_of=ref_now,
            primary_currency=primary_currency,
            balance_summary=balance_summary,
            monthly_income=monthly_income,
            monthly_expenses=monthly_expenses,
            monthly_refunds=monthly_refunds,
            net_cashflow=net_cashflow,
            previous_month_expenses=previous_expenses,
            expense_change_percent=expense_change_pct,
            monthly_cashflow_series=cashflow_points,
            spending_by_category=spending_by_category,
            top_merchants=top_merchants,
            balance_distribution=balance_distribution,
            upcoming_payments=forecast.items[:8],
            recent_transactions=recent_txs.items,
            recent_documents=recent_docs,
            sync_status=sync_items,
            observations=observations,
        )
