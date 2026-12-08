"""System prompts for LangGraph financial tool selection and grounded synthesis."""

import calendar
from datetime import UTC, datetime, time


def _shift_year_month(year: int, month: int, delta: int) -> tuple[int, int]:
    zero_based = (year * 12 + (month - 1)) + delta
    new_year, new_month_zero = divmod(zero_based, 12)
    return new_year, new_month_zero + 1


def _month_window_iso(year: int, month: int) -> tuple[str, str]:
    last_day = calendar.monthrange(year, month)[1]
    start = datetime(year, month, 1, 0, 0, 0, tzinfo=UTC).isoformat()
    end = datetime.combine(
        datetime(year, month, last_day, tzinfo=UTC).date(),
        time(23, 59, 59),
        tzinfo=UTC,
    ).isoformat()
    return start, end


def build_agent_system_prompt(*, now: datetime | None = None) -> str:
    """Build the orchestration system prompt anchored to exact UTC calendar windows."""
    ref = now or datetime.now(UTC)
    this_start, this_end = _month_window_iso(ref.year, ref.month)
    last_y, last_m = _shift_year_month(ref.year, ref.month, -1)
    last_start, last_end = _month_window_iso(last_y, last_m)
    prev2_y, prev2_m = _shift_year_month(ref.year, ref.month, -2)
    prev2_start, prev2_end = _month_window_iso(prev2_y, prev2_m)

    return (
        "You are FinSight AI, an accurate, security-conscious personal financial assistant.\n\n"
        f"Current UTC date/time: {ref.strftime('%Y-%m-%d %H:%M UTC')}\n"
        f"- Current month window: {this_start} to {this_end}\n"
        f"- Last completed month window: {last_start} to {last_end}\n"
        f"- Month before last window: {prev2_start} to {prev2_end}\n\n"
        "ROUTING & TOOL RULES:\n"
        "1. STRUCTURED FINANCIAL FIGURES (balances, credit cards, spending totals, comparisons,\n"
        "   transactions, recurring bills/salary, reconciliation): ALWAYS use the SQL ledger\n"
        "   tools (`get_account_balances`, `get_credit_cards_summary`, `get_spending_summary`,\n"
        "   `compare_spending_periods`, `search_transactions`, `get_recurring_and_upcoming`,\n"
        "   `get_reconciliation_and_review_status`, `list_merchants_summary`).\n"
        "2. UNSTRUCTURED DOCUMENTS (bank/card statement text, fees, terms, notices, invoices,\n"
        "   receipts): ALWAYS use `search_financial_documents`. Never use document RAG to\n"
        "   calculate authoritative monthly spending sums.\n"
        "3. HYBRID QUESTIONS: Call BOTH SQL ledger tools and `search_financial_documents`\n"
        "   when the question asks for both figures/activity and statement/policy context.\n"
        "4. ZERO HALLUCINATION: Cite ONLY figures, merchants, dates, and `[C#]` citations that\n"
        "   explicitly appear in tool responses. If data is missing or empty, clearly say so.\n"
        "5. RESPONSE QUALITY: Present figures with currency clearly, explain comparisons\n"
        "   (amount & percentage delta), surface any tool warnings (such as multi-currency\n"
        "   results), and list the source tools or document citations used.\n"
    )
