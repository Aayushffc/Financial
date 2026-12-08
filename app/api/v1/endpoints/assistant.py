"""API endpoints for the Phase 5 Batch 5 LangGraph Financial AI Assistant."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.dependencies import CurrentUser, DbSession
from app.modules.agent.schemas import AgentAnswerResponse, AgentQuestionRequest
from app.modules.agent.service import FinancialAgentService

router = APIRouter()


def get_agent_service(session: DbSession) -> FinancialAgentService:
    """Provide a FinancialAgentService bound to the active request DB session."""
    return FinancialAgentService(session)


AgentServiceDep = Annotated[FinancialAgentService, Depends(get_agent_service)]


@router.post(
    "/ask",
    response_model=AgentAnswerResponse,
    summary="Ask FinSight AI a question answered via LangGraph SQL tools and RAG citations",
)
async def ask_financial_assistant(
    payload: AgentQuestionRequest,
    current_user: CurrentUser,
    service: AgentServiceDep,
) -> AgentAnswerResponse:
    """Orchestrate SQL ledger tools and document RAG via LangGraph under strict user scope."""
    return await service.ask(current_user, payload)
