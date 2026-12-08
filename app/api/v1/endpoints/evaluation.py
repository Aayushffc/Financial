"""API endpoints for Phase 5 Batch 8 RAG and LangGraph Agent Evaluation."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.dependencies import CurrentUser, DbSession
from app.modules.evaluation.schemas import (
    AgentEvalCase,
    AgentEvalReport,
    AgentEvalSuiteRequest,
    RagEvalReport,
    RagEvalRequest,
)
from app.modules.evaluation.service import EvaluationService, default_agent_eval_cases

router = APIRouter()


def get_evaluation_service(session: DbSession) -> EvaluationService:
    """Provide an EvaluationService bound to the active request DB session."""
    return EvaluationService(session)


EvaluationServiceDep = Annotated[EvaluationService, Depends(get_evaluation_service)]


@router.get(
    "/benchmark-cases",
    response_model=list[AgentEvalCase],
    summary="List curated benchmark scenarios for FinSight AI agent evaluation",
)
async def list_benchmark_cases(current_user: CurrentUser) -> list[AgentEvalCase]:
    """Return curated SQL, RAG, and clarification benchmark cases."""
    _ = current_user
    return default_agent_eval_cases()


@router.post(
    "/run-rag",
    response_model=RagEvalReport,
    summary="Evaluate hybrid/semantic/keyword RAG retrieval Recall@K, MRR, and section fit",
)
async def evaluate_rag_retrieval(
    payload: RagEvalRequest,
    current_user: CurrentUser,
    service: EvaluationServiceDep,
) -> RagEvalReport:
    """Run retrieval evaluation queries strictly scoped to the authenticated user."""
    return await service.evaluate_retrieval(current_user, payload.cases)


@router.post(
    "/run-agent",
    response_model=AgentEvalReport,
    summary="Evaluate LangGraph agent tool selection, grounding, and answer accuracy",
)
async def evaluate_agent_suite(
    current_user: CurrentUser,
    service: EvaluationServiceDep,
    payload: AgentEvalSuiteRequest | None = None,
) -> AgentEvalReport:
    """Run benchmark scenarios through LangGraph and return a structured scorecard."""
    cases = payload.cases if payload is not None else None
    return await service.evaluate_agent_cases(current_user, cases)
