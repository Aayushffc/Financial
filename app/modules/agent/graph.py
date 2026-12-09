"""LangGraph StateGraph orchestrating financial SQL tools, RAG evidence, and synthesis."""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ai_security import redact_sensitive_financial_text
from app.core.config import settings
from app.core.exceptions import AppError, DomainValidationError
from app.infra.llm.client import GroqLLMClient
from app.models.financial_account import AccountType, FinancialAccount
from app.models.transaction import (
    PaymentMethod,
    TransactionDirection,
    TransactionKind,
    TransactionStatus,
)
from app.models.user import User
from app.modules.agent.prompts import build_agent_system_prompt
from app.modules.agent.schemas import (
    AgentAnswerResponse,
    AgentToolTraceItem,
    TokenUsageSummary,
)
from app.modules.ai_tools.registry import FinancialToolRegistry, resolve_category_filter
from app.modules.ai_tools.schemas import ToolInvocationResult
from app.modules.rag.schemas import DocumentCitation
from app.repositories.account_repository import FinancialAccountRepository
from app.schemas.account import FinancialAccountCreate
from app.schemas.transaction import TransactionCreate
from app.services.account_service import AccountService
from app.services.transaction_service import TransactionService


class AgentGraphState(BaseModel):
    """Typed LangGraph state carried across planner, tool executor, and finalizer nodes."""

    question: str
    messages: list[dict[str, Any]] = Field(default_factory=list)
    step_count: int = 0
    max_steps: int = 5
    pending_tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    trace: list[AgentToolTraceItem] = Field(default_factory=list)
    used_tools: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    citations: list[DocumentCitation] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    final_answer: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


def _parse_tool_arguments(raw_arguments: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Decode OpenAI/Groq tool arguments JSON string safely."""
    if raw_arguments is None or raw_arguments == "":
        return {}, None
    if isinstance(raw_arguments, dict):
        return raw_arguments, None
    if isinstance(raw_arguments, str):
        try:
            parsed = json.loads(raw_arguments)
        except ValueError as exc:
            return None, f"Invalid JSON tool arguments: {exc}"
        if not isinstance(parsed, dict):
            return None, "Tool arguments JSON must decode to an object."
        return parsed, None
    return None, "Unsupported tool arguments format."


def _determine_intent(
    trace: list[AgentToolTraceItem],
) -> Literal["sql_ledger", "document_rag", "hybrid", "general"]:
    """Classify the executed tool footprint as SQL, RAG, hybrid, or general."""
    sources = {
        item.data_source
        for item in trace
        if item.data_source in ("sql_ledger", "document_rag")
    }
    if "sql_ledger" in sources and "document_rag" in sources:
        return "hybrid"
    if "sql_ledger" in sources:
        return "sql_ledger"
    if "document_rag" in sources:
        return "document_rag"
    return "general"


def _compute_confidence(
    trace: list[AgentToolTraceItem],
    warnings: list[str],
) -> Literal["high", "medium", "low"]:
    """Estimate grounding confidence from tool execution outcomes."""
    if not trace:
        return "medium"
    successes = [item for item in trace if item.success]
    if not successes:
        return "low"
    if len(successes) == len(trace) and not warnings:
        return "high"
    return "medium"


class _AgentRecordTransactionInput(BaseModel):
    """Input schema for agent-initiated ledger transaction recording."""

    amount: Decimal = Field(gt=Decimal("0"))
    description: str = Field(min_length=1, max_length=255)
    direction: Literal["debit", "credit"] = "debit"
    kind: Literal["expense", "income", "refund", "transfer", "card_payment"] = "expense"
    category: str | None = Field(default=None, max_length=64)
    merchant_name: str | None = Field(default=None, max_length=160)
    payment_method: Literal[
        "cash",
        "upi",
        "credit_card",
        "debit_card",
        "net_banking",
        "bank_transfer",
        "auto_debit",
    ] = "upi"
    account_name_or_hint: str | None = Field(default=None, max_length=120)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    occurred_at: datetime | None = None


_RECORD_TRANSACTION_OPENAI_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "record_transaction",
        "description": (
            "Save a real expense, income, refund, or card payment transaction into the user's "
            "PostgreSQL ledger and update the linked account's balance. Always use the user's "
            "default currency unless explicitly stated otherwise."
        ),
        "parameters": _AgentRecordTransactionInput.model_json_schema(),
    },
}


async def _resolve_agent_target_account(
    *,
    user: User,
    session: AsyncSession,
    payment_method: PaymentMethod,
    hint: str | None,
) -> FinancialAccount:
    """Resolve an active user account from hint/payment method or raise a clear choice list."""
    repo = FinancialAccountRepository(session)
    accounts = await repo.list_by_user(user.id, active_only=True, include_card=True)
    cleaned_hint = hint.strip().lower() if hint and hint.strip() else None

    if cleaned_hint:
        matches: list[FinancialAccount] = []
        for acc in accounts:
            card_last4 = acc.credit_card.last_four_digits.lower() if acc.credit_card else ""
            fields = (
                acc.name.lower(),
                (acc.institution or "").lower(),
                (acc.masked_number or "").lower(),
                card_last4,
                acc.account_type.value.lower(),
            )
            if any(cleaned_hint in field for field in fields if field):
                matches.append(acc)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(acc.name for acc in matches)
            raise DomainValidationError(
                f"Multiple accounts match '{hint}': {names}. Please specify which one."
            )
        if "cash" in cleaned_hint:
            created_cash = await AccountService(session).create_account(
                user,
                FinancialAccountCreate(
                    name="Cash",
                    account_type=AccountType.CASH,
                    currency=user.default_currency,
                    current_balance=Decimal("0.00"),
                    is_active=True,
                ),
            )
            cash_acc = await repo.get_by_id_for_user(created_cash.id, user.id, include_card=False)
            if cash_acc is not None:
                return cash_acc

    if payment_method == PaymentMethod.CASH:
        cash_accounts = [acc for acc in accounts if acc.account_type == AccountType.CASH]
        if len(cash_accounts) >= 1:
            return cash_accounts[0]
        created_cash = await AccountService(session).create_account(
            user,
            FinancialAccountCreate(
                name="Cash",
                account_type=AccountType.CASH,
                currency=user.default_currency,
                current_balance=Decimal("0.00"),
                is_active=True,
            ),
        )
        cash_acc = await repo.get_by_id_for_user(created_cash.id, user.id, include_card=False)
        if cash_acc is not None:
            return cash_acc

    if not accounts:
        raise DomainValidationError(
            "You have no active financial accounts yet. Add a bank, cash, or card account first."
        )

    if payment_method == PaymentMethod.CREDIT_CARD:
        card_accounts = [acc for acc in accounts if acc.account_type == AccountType.CREDIT_CARD]
        if len(card_accounts) == 1:
            return card_accounts[0]
    else:
        bank_accounts = [acc for acc in accounts if acc.account_type == AccountType.BANK]
        if len(bank_accounts) == 1:
            return bank_accounts[0]

    if len(accounts) == 1:
        return accounts[0]

    available_names = ", ".join(acc.name for acc in accounts)
    raise DomainValidationError(
        f"Multiple active accounts found ({available_names}). Please specify which account to use."
    )


async def _execute_agent_record_transaction(
    *,
    user: User,
    session: AsyncSession,
    raw_args: dict[str, Any],
) -> ToolInvocationResult:
    """Validate and persist a chat-logged Transaction via ``TransactionService``."""
    try:
        parsed = _AgentRecordTransactionInput.model_validate(raw_args)
    except Exception as exc:
        raise DomainValidationError(f"Invalid transaction arguments: {exc}") from exc

    try:
        pm = PaymentMethod(parsed.payment_method)
    except ValueError:
        pm = PaymentMethod.UPI

    try:
        amount = parsed.amount.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise DomainValidationError("Amount must be a valid positive number.") from exc

    target_account = await _resolve_agent_target_account(
        user=user,
        session=session,
        payment_method=pm,
        hint=parsed.account_name_or_hint,
    )
    resolved_currency = (parsed.currency or user.default_currency or "INR").strip().upper()
    resolved_category = resolve_category_filter(parsed.category)
    occurred_at = parsed.occurred_at or datetime.now(UTC)

    created = await TransactionService(session).create_transaction(
        user,
        TransactionCreate(
            account_id=target_account.id,
            direction=TransactionDirection(parsed.direction),
            kind=TransactionKind(parsed.kind),
            amount=amount,
            currency=resolved_currency,
            occurred_at=occurred_at,
            merchant_name=parsed.merchant_name.strip() if parsed.merchant_name else None,
            description=parsed.description.strip(),
            category=resolved_category,
            payment_method=pm,
            status=TransactionStatus.POSTED,
            adjust_account_balance=True,
        ),
    )
    updated_account = await FinancialAccountRepository(session).get_by_id_for_user(
        target_account.id,
        user.id,
        include_card=False,
    )
    updated_bal = (
        str(updated_account.current_balance)
        if updated_account is not None
        else str(target_account.current_balance)
    )
    return ToolInvocationResult(
        tool_name="record_transaction",
        data_source="sql_ledger",
        read_only=False,
        executed_at=datetime.now(UTC),
        source_summary=(
            f"Recorded {created.transaction.direction.value} of "
            f"{created.transaction.currency} {created.transaction.amount} "
            f"on {target_account.name}"
        ),
        warnings=[],
        data={
            "transaction_id": str(created.transaction.id),
            "account_id": str(target_account.id),
            "account_name": target_account.name,
            "account_type": target_account.account_type.value,
            "updated_account_balance": updated_bal,
            "amount": str(created.transaction.amount),
            "currency": created.transaction.currency,
            "direction": created.transaction.direction.value,
            "kind": created.transaction.kind.value,
            "category": created.transaction.category,
            "merchant_name": created.transaction.merchant_name,
            "description": created.transaction.description,
            "payment_method": created.transaction.payment_method.value,
            "occurred_at": created.transaction.occurred_at.isoformat(),
        },
    )


def build_financial_agent_graph(
    *,
    user: User,
    session: AsyncSession,
    registry: FinancialToolRegistry,
    llm_client: GroqLLMClient,
) -> Any:
    """Compile a user-scoped LangGraph StateGraph coordinating SQL + RAG tools."""
    openai_tools = [*registry.to_openai_tools(), _RECORD_TRANSACTION_OPENAI_TOOL]

    async def planner_node(state: AgentGraphState) -> dict[str, Any]:
        """Ask Groq whether to invoke tools or produce the final grounded answer."""
        messages = list(state.messages)
        allow_more_tools = state.step_count < state.max_steps

        if not allow_more_tools:
            synthesis_messages = [
                *messages,
                {
                    "role": "system",
                    "content": (
                        "Tool budget reached. Provide the clearest possible grounded answer "
                        "using only the evidence already gathered above, and mention any gaps."
                    ),
                },
            ]
            completion = await llm_client.chat_with_tools(
                messages=synthesis_messages,
                tools=None,
                tool_choice=None,
                temperature=0.0,
            )
            return {
                "messages": [*messages, completion.raw_message],
                "pending_tool_calls": [],
                "input_tokens": state.input_tokens + completion.usage.input_tokens,
                "output_tokens": state.output_tokens + completion.usage.output_tokens,
                "total_tokens": state.total_tokens + completion.usage.total_tokens,
                "final_answer": completion.content
                or "Unable to synthesize an answer from the retrieved financial evidence.",
            }

        completion = await llm_client.chat_with_tools(
            messages=messages,
            tools=openai_tools,
            tool_choice="auto",
            temperature=0.0,
        )
        updated_messages = [*messages, completion.raw_message]
        next_in = state.input_tokens + completion.usage.input_tokens
        next_out = state.output_tokens + completion.usage.output_tokens
        next_tot = state.total_tokens + completion.usage.total_tokens
        if completion.tool_calls:
            return {
                "messages": updated_messages,
                "pending_tool_calls": completion.tool_calls,
                "input_tokens": next_in,
                "output_tokens": next_out,
                "total_tokens": next_tot,
            }
        return {
            "messages": updated_messages,
            "pending_tool_calls": [],
            "input_tokens": next_in,
            "output_tokens": next_out,
            "total_tokens": next_tot,
            "final_answer": completion.content
            or "No matching financial records or document evidence were available to answer.",
        }

    def route_after_planner(state: AgentGraphState) -> str:
        """Route to tool execution when tool calls remain within budget, else finalize."""
        if state.pending_tool_calls and state.step_count < state.max_steps:
            return "execute_tools"
        return "finalize"

    async def execute_tools_node(state: AgentGraphState) -> dict[str, Any]:
        """Execute pending read-only tools strictly scoped to ``user`` and ``session``."""
        next_step = state.step_count + 1
        messages = list(state.messages)
        trace = list(state.trace)
        used_tools = list(state.used_tools)
        sources = list(state.sources)
        citations = list(state.citations)
        warnings = list(state.warnings)

        for idx, tc in enumerate(state.pending_tool_calls, start=1):
            call_id = str(tc.get("id") or f"call_{next_step}_{idx}")
            fn_raw = tc.get("function")
            fn_block: dict[str, Any] = fn_raw if isinstance(fn_raw, dict) else {}
            tool_name = str(fn_block.get("name") or "").strip()

            if len(trace) >= settings.AI_MAX_TOOL_CALLS_PER_RUN:
                limit_err = (
                    f"Tool call budget exceeded (max {settings.AI_MAX_TOOL_CALLS_PER_RUN} per run)."
                )
                trace.append(
                    AgentToolTraceItem(
                        step=next_step,
                        tool_name=tool_name or "unknown",
                        data_source="unknown",
                        arguments={},
                        source_summary="Tool budget exceeded",
                        success=False,
                        error=limit_err,
                    )
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": tool_name or "unknown",
                        "content": json.dumps({"error": limit_err}),
                    }
                )
                continue

            parsed_args, arg_error = _parse_tool_arguments(fn_block.get("arguments"))

            if not tool_name or arg_error is not None or parsed_args is None:
                err_msg = arg_error or "Tool call omitted function name."
                trace.append(
                    AgentToolTraceItem(
                        step=next_step,
                        tool_name=tool_name or "unknown",
                        data_source="unknown",
                        arguments={},
                        source_summary="Invalid tool call payload",
                        success=False,
                        error=err_msg,
                    )
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": tool_name or "unknown",
                        "content": json.dumps({"error": err_msg}),
                    }
                )
                continue

            try:
                if tool_name == "record_transaction":
                    result = await _execute_agent_record_transaction(
                        user=user,
                        session=session,
                        raw_args=parsed_args,
                    )
                else:
                    result = await registry.invoke(
                        user=user,
                        session=session,
                        tool_name=tool_name,
                        arguments=parsed_args,
                    )
                if tool_name not in used_tools:
                    used_tools.append(tool_name)
                if result.source_summary and result.source_summary not in sources:
                    sources.append(result.source_summary)
                for warn in result.warnings:
                    if warn and warn not in warnings:
                        warnings.append(warn)

                tool_payload: dict[str, Any] = {
                    "source_summary": result.source_summary,
                    "warnings": result.warnings,
                    "data": result.data,
                }
                if tool_name == "search_financial_documents":
                    raw_citations = result.data.get("citations")
                    if isinstance(raw_citations, list):
                        for raw_cit in raw_citations:
                            if isinstance(raw_cit, dict):
                                citations.append(DocumentCitation.model_validate(raw_cit))
                    # Pass concise citations + evidence metadata to keep context tight.
                    tool_payload["data"] = {
                        "question": result.data.get("question"),
                        "sufficient_evidence": result.data.get("sufficient_evidence"),
                        "citations": raw_citations or [],
                        "evidence_boundary_note": result.data.get("evidence_boundary_note"),
                    }

                trace.append(
                    AgentToolTraceItem(
                        step=next_step,
                        tool_name=tool_name,
                        data_source=result.data_source,
                        arguments=parsed_args,
                        source_summary=result.source_summary,
                        warnings=result.warnings,
                        success=True,
                    )
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": tool_name,
                        "content": json.dumps(tool_payload),
                    }
                )
            except AppError as exc:
                trace.append(
                    AgentToolTraceItem(
                        step=next_step,
                        tool_name=tool_name,
                        data_source="unknown",
                        arguments=parsed_args,
                        source_summary="Tool execution rejected",
                        success=False,
                        error=exc.message,
                    )
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": tool_name,
                        "content": json.dumps({"error": exc.message, "code": exc.error_code}),
                    }
                )

        return {
            "messages": messages,
            "step_count": next_step,
            "pending_tool_calls": [],
            "trace": trace,
            "used_tools": used_tools,
            "sources": sources,
            "citations": citations,
            "warnings": warnings,
        }

    def finalize_node(state: AgentGraphState) -> dict[str, Any]:
        """Deduplicate document citations into readable source references."""
        sources = list(state.sources)
        for cit in state.citations:
            page_txt = f"p.{cit.page_number}" if cit.page_number is not None else "p.n/a"
            ref = f"[{cit.citation_label}] {cit.document_title} ({cit.section_type}, {page_txt})"
            if ref not in sources:
                sources.append(ref)
        return {"sources": sources}

    workflow = StateGraph(AgentGraphState)
    workflow.add_node("planner", planner_node)
    workflow.add_node("execute_tools", execute_tools_node)
    workflow.add_node("finalize", finalize_node)

    workflow.add_edge(START, "planner")
    workflow.add_conditional_edges(
        "planner",
        route_after_planner,
        {
            "execute_tools": "execute_tools",
            "finalize": "finalize",
        },
    )
    workflow.add_edge("execute_tools", "planner")
    workflow.add_edge("finalize", END)
    return workflow.compile()


def _extract_clarifications(raw_answer: str) -> tuple[str, bool, list[str]]:
    """Strip explicit [CLARIFY] marker and extract concise follow-up questions if present."""
    stripped = raw_answer.strip()
    if not stripped.upper().startswith("[CLARIFY]"):
        return stripped, False, []
    cleaned = stripped[len("[CLARIFY]") :].strip()
    questions = [
        line.strip(" -*\t")
        for line in cleaned.splitlines()
        if "?" in line
    ]
    if not questions and "?" in cleaned:
        questions = [cleaned]
    return cleaned, True, questions[:3]


def state_to_agent_response(
    final_state: Mapping[str, Any],
    *,
    include_trace: bool,
) -> AgentAnswerResponse:
    """Serialize completed LangGraph ``AgentGraphState`` into API response schema."""
    trace = list(final_state["trace"])
    warnings = list(final_state["warnings"])
    intent = _determine_intent(trace)
    raw_answer = redact_sensitive_financial_text(str(final_state["final_answer"]))
    answer, needs_clarification, clarification_questions = _extract_clarifications(raw_answer)
    confidence = "low" if needs_clarification else _compute_confidence(trace, warnings)
    grounded = (not needs_clarification) and bool(trace) and any(item.success for item in trace)
    return AgentAnswerResponse(
        question=str(final_state["question"]),
        answer=answer,
        intent=intent,
        grounded=grounded,
        confidence=confidence,
        needs_clarification=needs_clarification,
        clarification_questions=clarification_questions,
        used_tools=list(final_state["used_tools"]),
        tool_calls_count=len(trace),
        sources=list(final_state["sources"]),
        citations=list(final_state["citations"]),
        warnings=warnings,
        trace=trace if include_trace else [],
        token_usage=TokenUsageSummary(
            input_tokens=int(final_state.get("input_tokens", 0)),
            output_tokens=int(final_state.get("output_tokens", 0)),
            total_tokens=int(final_state.get("total_tokens", 0)),
        ),
        generated_at=datetime.now(UTC),
    )


def create_initial_agent_state(
    *,
    question: str,
    max_steps: int,
    history_messages: Sequence[dict[str, Any]] | None = None,
    context_summary: dict[str, Any] | None = None,
    now: datetime | None = None,
    default_currency: str = "INR",
) -> AgentGraphState:
    """Create initial LangGraph state with anchored system prompt, history, and question."""
    system_prompt = build_agent_system_prompt(
        now=now,
        context_summary=context_summary,
        default_currency=default_currency,
    )
    prior_turns = list(history_messages) if history_messages else []
    return AgentGraphState(
        question=question.strip(),
        messages=[
            {"role": "system", "content": system_prompt},
            *prior_turns,
            {"role": "user", "content": question.strip()},
        ],
        step_count=0,
        max_steps=max_steps,
    )
