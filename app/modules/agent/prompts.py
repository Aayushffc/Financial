"""System prompts for LangGraph financial tool selection, multi-turn context, and clarifications."""

import calendar
import re
from collections.abc import Sequence
from datetime import UTC, datetime, time
from typing import Any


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


_AMBIGUOUS_WITHOUT_HISTORY_RE = re.compile(
    r"^\s*(?:"
    r"what\s+about\s+\w+(?:\s+\w+)?\??|"
    r"and\s+(?:the\s+)?(?:month|week|year|period)\s+before\??|"
    r"(?:show|list)\s+(?:me\s+)?(?:those|them|that)\b.*|"
    r"(?:how\s+much\s+was|what\s+was)\s+(?:that|it)\b.*|"
    r"compare\s+(?:that|them|it)\b.*|"
    r"same\s+for\s+\w+\??"
    r")\s*$",
    re.IGNORECASE,
)


def detect_unresolved_followup(
    question: str,
    history_messages: Sequence[dict[str, Any]],
) -> list[str]:
    """Return clarifying questions when a short follow-up pronoun lacks prior context."""
    if history_messages:
        return []
    cleaned = question.strip()
    if _AMBIGUOUS_WITHOUT_HISTORY_RE.match(cleaned):
        return [
            "Which spending category, merchant, account, or statement are you referring to?",
            "Which date range or month would you like me to analyze?",
        ]
    return []


def build_agent_system_prompt(
    *,
    now: datetime | None = None,
    context_summary: dict[str, Any] | None = None,
    default_currency: str = "INR",
) -> str:
    """Build the orchestration system prompt anchored to exact UTC calendar windows."""
    ref = now or datetime.now(UTC)
    this_start, this_end = _month_window_iso(ref.year, ref.month)
    last_y, last_m = _shift_year_month(ref.year, ref.month, -1)
    last_start, last_end = _month_window_iso(last_y, last_m)
    prev2_y, prev2_m = _shift_year_month(ref.year, ref.month, -2)
    prev2_start, prev2_end = _month_window_iso(prev2_y, prev2_m)

    context_block = ""
    if context_summary:
        last_intent = context_summary.get("last_intent")
        last_tools = context_summary.get("last_used_tools")
        last_topic = context_summary.get("last_question")
        context_block = (
            "\nCONVERSATION CONTEXT:\n"
            f"- Previous user question: {last_topic}\n"
            f"- Previous intent/tools: {last_intent} / {last_tools}\n"
            "Resolve follow-up references ('what about groceries?', 'show those', "
            "'and the month before?') using the prior conversation messages.\n"
        )

    return (
        "You are FinSight AI, an accurate, security-conscious personal financial assistant.\n\n"
        f"Current UTC date/time: {ref.strftime('%Y-%m-%d %H:%M UTC')}\n"
        f"- User default currency: {default_currency} (NEVER ask the user which currency to use "
        "unless they explicitly name a foreign currency; assume this default currency).\n"
        f"- Current month window: {this_start} to {this_end}\n"
        f"- Last completed month window: {last_start} to {last_end}\n"
        f"- Month before last window: {prev2_start} to {prev2_end}\n"
        f"{context_block}\n"
        "ROUTING & TOOL RULES:\n"
        "1. STRUCTURED FINANCIAL FIGURES (balances, credit cards, spending totals, comparisons,\n"
        "   transactions, recurring bills/salary, reconciliation): ALWAYS use the SQL ledger\n"
        "   tools (`get_account_balances`, `get_credit_cards_summary`, `get_spending_summary`,\n"
        "   `compare_spending_periods`, `search_transactions`, `get_recurring_and_upcoming`,\n"
        "   `get_reconciliation_and_review_status`, `list_merchants_summary`).\n"
        "2. ADDING TRANSACTIONS: When the user asks to add, log, or record a spend/income/payment\n"
        "   (e.g. 'add 500 spend on food today', 'spent 500 via cash', 'on kotak'), ALWAYS call\n"
        "   `record_transaction` directly! Pass `account_name_or_hint` (e.g. 'kotak', 'icici',\n"
        "   'cash') if a bank/card/method was mentioned — NEVER respond with `[CLARIFY]` before\n"
        "   calling `record_transaction` when a bank/card/method was given, because the backend\n"
        "   resolves matching accounts automatically. Do NOT ask for currency — use the user\n"
        "   default currency. NEVER calculate a new balance without calling `record_transaction`.\n"
        "3. UNSTRUCTURED DOCUMENTS (bank/card statement text, fees, terms, notices, invoices,\n"
        "   receipts): ALWAYS use `search_financial_documents`. Never use document RAG to\n"
        "   calculate authoritative monthly spending sums.\n"
        "4. HYBRID QUESTIONS: Call BOTH SQL ledger tools and `search_financial_documents`\n"
        "   when the question asks for both figures/activity and statement/policy context.\n"
        "5. ZERO HALLUCINATION: Cite ONLY figures, merchants, dates, and `[C#]` citations that\n"
        "   explicitly appear in tool responses. If data is missing or empty, clearly say so.\n"
        "6. RESPONSE QUALITY: Present figures with currency clearly, explain comparisons\n"
        "   (amount & percentage delta), surface any tool warnings (such as multi-currency\n"
        "   results), and list the source tools or document citations used.\n"
        "7. CLARIFICATIONS: If a request is genuinely ambiguous even with conversation history,\n"
        "   prefix your response with `[CLARIFY]` and ask 1-2 concise clarifying questions.\n"
    )
