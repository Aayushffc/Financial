"""Application service orchestrating the LangGraph financial assistant."""

import asyncio
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ai_security import (
    ai_logger,
    ai_metrics,
    ai_rate_limiter,
    assert_safe_ai_input,
)
from app.core.config import settings
from app.core.exceptions import ExternalServiceError
from app.infra.llm.client import GroqLLMClient
from app.models.user import User
from app.modules.agent.graph import (
    _curated_tool_call,
    build_financial_agent_graph,
    create_initial_agent_state,
    state_to_agent_response,
)
from app.modules.agent.prompts import detect_unresolved_followup
from app.modules.agent.schemas import AgentAnswerResponse, AgentQuestionRequest
from app.modules.ai_tools.registry import FinancialToolRegistry


class FinancialAgentService:
    """Executes user-scoped multi-tool financial Q&A through LangGraph."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        registry: FinancialToolRegistry | None = None,
        llm_client: GroqLLMClient | None = None,
    ) -> None:
        """Initialize the LangGraph agent service with DB session, tools, and LLM client."""
        self.session = session
        self.registry = registry or FinancialToolRegistry()
        self.llm_client = llm_client or GroqLLMClient()

    async def ask(
        self,
        user: User,
        payload: AgentQuestionRequest,
        *,
        history_messages: Sequence[dict[str, Any]] | None = None,
        context_summary: dict[str, Any] | None = None,
        now: datetime | None = None,
        enforce_rate_limit: bool = True,
    ) -> AgentAnswerResponse:
        """Run the LangGraph assistant workflow strictly scoped to ``user``."""
        started = time.perf_counter()
        if enforce_rate_limit:
            ai_rate_limiter.check_and_consume(user_id=user.id, scope="assistant")
        assert_safe_ai_input(payload.question, context="assistant_question")

        prior = list(history_messages) if history_messages else []
        clarifications = detect_unresolved_followup(payload.question, prior)
        if clarifications:
            response = AgentAnswerResponse(
                question=payload.question.strip(),
                answer=(
                    "Could you clarify a bit more so I check the exact financial data?\n- "
                    + "\n- ".join(clarifications)
                ),
                intent="general",
                grounded=False,
                confidence="low",
                needs_clarification=True,
                clarification_questions=clarifications,
                generated_at=now or datetime.now(UTC),
            )
            duration_ms = (time.perf_counter() - started) * 1000.0
            ai_metrics.record_agent_run(
                intent=response.intent,
                used_tools=[],
                tool_calls_count=0,
                tool_failures_count=0,
                needs_clarification=True,
                duration_ms=duration_ms,
            )
            return response

        if not self.llm_client.is_configured and _curated_tool_call(payload.question) is None:
            ai_metrics.record_error_or_timeout()
            raise ExternalServiceError(
                "Groq API key is required to run the financial AI assistant."
            )

        graph = build_financial_agent_graph(
            user=user,
            session=self.session,
            registry=self.registry,
            llm_client=self.llm_client,
        )
        initial_state = create_initial_agent_state(
            question=payload.question,
            max_steps=payload.max_steps,
            history_messages=prior,
            context_summary=context_summary,
            now=now,
            default_currency=user.default_currency,
        )
        try:
            final_state = await asyncio.wait_for(
                graph.ainvoke(initial_state),
                timeout=settings.AI_REQUEST_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            ai_metrics.record_error_or_timeout()
            ai_logger.error(
                "Assistant workflow timed out after %.1fs user=%s",
                settings.AI_REQUEST_TIMEOUT_SECONDS,
                str(user.id)[:8],
            )
            raise ExternalServiceError(
                "Financial assistant request timed out; please retry with a narrower question."
            ) from exc
        except Exception:
            ai_metrics.record_error_or_timeout()
            raise

        response = state_to_agent_response(
            final_state,
            include_trace=payload.include_trace,
        )
        duration_ms = (time.perf_counter() - started) * 1000.0
        failures_count = sum(1 for item in final_state["trace"] if not item.success)
        ai_metrics.record_agent_run(
            intent=response.intent,
            used_tools=response.used_tools,
            tool_calls_count=response.tool_calls_count,
            tool_failures_count=failures_count,
            needs_clarification=response.needs_clarification,
            duration_ms=duration_ms,
            input_tokens=response.token_usage.input_tokens,
            output_tokens=response.token_usage.output_tokens,
            total_tokens=response.token_usage.total_tokens,
        )
        ai_logger.info(
            "Agent run complete user=%s intent=%s grounded=%s tools=%s calls=%d duration_ms=%.1f",
            str(user.id)[:8],
            response.intent,
            response.grounded,
            ",".join(response.used_tools) or "none",
            response.tool_calls_count,
            duration_ms,
        )
        return response
