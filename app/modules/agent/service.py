"""Application service orchestrating the LangGraph financial assistant."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ExternalServiceError
from app.infra.llm.client import GroqLLMClient
from app.models.user import User
from app.modules.agent.graph import (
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
    ) -> AgentAnswerResponse:
        """Run the LangGraph assistant workflow strictly scoped to ``user``."""
        prior = list(history_messages) if history_messages else []
        clarifications = detect_unresolved_followup(payload.question, prior)
        if clarifications:
            return AgentAnswerResponse(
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

        if not self.llm_client.is_configured:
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
        )
        final_state = await graph.ainvoke(initial_state)
        return state_to_agent_response(
            final_state,
            include_trace=payload.include_trace,
        )
