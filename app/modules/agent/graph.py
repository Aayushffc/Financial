"""LangGraph StateGraph orchestrating financial SQL tools, RAG evidence, and synthesis."""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ai_security import redact_sensitive_financial_text
from app.core.config import settings
from app.core.exceptions import AppError
from app.infra.llm.client import GroqLLMClient
from app.models.user import User
from app.modules.agent.prompts import build_agent_system_prompt
from app.modules.agent.schemas import (
    AgentAnswerResponse,
    AgentToolTraceItem,
    TokenUsageSummary,
)
from app.modules.ai_tools.registry import FinancialToolRegistry
from app.modules.rag.schemas import DocumentCitation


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


def build_financial_agent_graph(
    *,
    user: User,
    session: AsyncSession,
    registry: FinancialToolRegistry,
    llm_client: GroqLLMClient,
) -> Any:
    """Compile a user-scoped LangGraph StateGraph coordinating SQL + RAG tools."""
    openai_tools = registry.to_openai_tools()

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
) -> AgentGraphState:
    """Create initial LangGraph state with anchored system prompt, history, and question."""
    system_prompt = build_agent_system_prompt(now=now, context_summary=context_summary)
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
