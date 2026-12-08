"""API endpoints for Phase 5 Batches 5-6 LangGraph Financial Assistant & Conversations."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.core.ai_security import ai_metrics
from app.modules.agent.conversation_service import ConversationService
from app.modules.agent.schemas import (
    AgentAnswerResponse,
    AgentQuestionRequest,
    ConversationChatRequest,
    ConversationCreateRequest,
    ConversationListResponse,
    ConversationResponse,
    ConversationTurnResponse,
)
from app.modules.agent.service import FinancialAgentService

router = APIRouter()


def get_agent_service(session: DbSession) -> FinancialAgentService:
    """Provide a FinancialAgentService bound to the active request DB session."""
    return FinancialAgentService(session)


def get_conversation_service(session: DbSession) -> ConversationService:
    """Provide a ConversationService wired to the active DB session and LangGraph agent."""
    return ConversationService(session)


AgentServiceDep = Annotated[FinancialAgentService, Depends(get_agent_service)]
ConversationServiceDep = Annotated[ConversationService, Depends(get_conversation_service)]


@router.get(
    "/metrics",
    summary="Inspect live AI execution, latency, rate-limit, and safety metrics",
)
async def get_ai_observability_metrics(current_user: CurrentUser) -> dict[str, Any]:
    """Return structured AI observability counters without leaking sensitive data."""
    _ = current_user
    return ai_metrics.snapshot()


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


@router.get(
    "/conversations",
    response_model=ConversationListResponse,
    summary="List persistent assistant conversations owned by the authenticated user",
)
async def list_conversations(
    current_user: CurrentUser,
    service: ConversationServiceDep,
    include_archived: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ConversationListResponse:
    """Return paginated assistant conversation metadata scoped strictly to the user."""
    return await service.list_conversations(
        current_user,
        include_archived=include_archived,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/conversations",
    response_model=ConversationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new persistent assistant conversation thread",
)
async def create_conversation(
    payload: ConversationCreateRequest,
    current_user: CurrentUser,
    service: ConversationServiceDep,
) -> ConversationResponse:
    """Create a persistent conversation record owned by the authenticated user."""
    return await service.create_conversation(current_user, payload)


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationResponse,
    summary="Fetch a persistent assistant conversation and its ordered message history",
)
async def get_conversation(
    conversation_id: uuid.UUID,
    current_user: CurrentUser,
    service: ConversationServiceDep,
) -> ConversationResponse:
    """Retrieve one conversation and its chronological turn history."""
    return await service.get_conversation(current_user, conversation_id)


@router.delete(
    "/conversations/{conversation_id}",
    response_model=ConversationResponse,
    summary="Archive a persistent assistant conversation thread",
)
async def archive_conversation(
    conversation_id: uuid.UUID,
    current_user: CurrentUser,
    service: ConversationServiceDep,
) -> ConversationResponse:
    """Archive a conversation belonging to the authenticated user."""
    return await service.archive_conversation(current_user, conversation_id)


@router.post(
    "/chat",
    response_model=ConversationTurnResponse,
    summary="Send a multi-turn conversational message with persisted history & memory",
)
async def chat_with_assistant(
    payload: ConversationChatRequest,
    current_user: CurrentUser,
    service: ConversationServiceDep,
) -> ConversationTurnResponse:
    """Execute one multi-turn LangGraph turn and persist both messages in PostgreSQL."""
    return await service.chat(current_user, payload)
