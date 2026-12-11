"""Phase 5 Batch 8 Evaluation Service measuring RAG retrieval & agent reliability."""

import time
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ai_security import ai_rate_limiter
from app.core.exceptions import AppError
from app.models.user import User
from app.modules.agent.schemas import AgentQuestionRequest
from app.modules.agent.service import FinancialAgentService
from app.modules.evaluation.schemas import (
    AgentEvalCase,
    AgentEvalCaseResult,
    AgentEvalReport,
    RagEvalCase,
    RagEvalCaseResult,
    RagEvalReport,
)
from app.modules.rag.retrieval_service import DocumentRetrievalService
from app.modules.rag.schemas import DocumentSearchRequest


def default_agent_eval_cases() -> list[AgentEvalCase]:
    """Return curated benchmark test scenarios spanning SQL, RAG, and clarification safety."""
    return [
        AgentEvalCase(
            case_id="sql_food_comparison",
            question=(
                "How much did I spend on food last month, and did I spend more than "
                "the month before?"
            ),
            expected_intent="sql_ledger",
            expected_tools=["compare_spending_periods"],
            expect_grounded=True,
            expect_clarification=False,
        ),
        AgentEvalCase(
            case_id="sql_credit_card_utilization",
            question="What is my credit card utilization percentage and next payment due date?",
            expected_intent="sql_ledger",
            expected_tools=["get_credit_cards_summary"],
            expect_grounded=True,
            expect_clarification=False,
        ),
        AgentEvalCase(
            case_id="sql_account_balances",
            question="Show my current bank balances vs credit card liabilities.",
            expected_intent="sql_ledger",
            expected_tools=["get_account_balances"],
            expect_grounded=True,
            expect_clarification=False,
        ),
        AgentEvalCase(
            case_id="rag_statement_fees",
            question="What does my statement say about annual maintenance or late payment fees?",
            expected_intent="document_rag",
            expected_tools=["search_financial_documents"],
            expect_grounded=True,
            expect_clarification=False,
        ),
        AgentEvalCase(
            case_id="sql_recurring_forecast",
            question="Which subscriptions, EMIs, or bills are due in the next 30 days?",
            expected_intent="sql_ledger",
            expected_tools=["get_recurring_and_upcoming"],
            expect_grounded=True,
            expect_clarification=False,
        ),
        AgentEvalCase(
            case_id="clarify_ambiguous_followup",
            question="What about groceries?",
            expected_intent="general",
            expected_tools=[],
            expect_grounded=False,
            expect_clarification=True,
        ),
    ]


class EvaluationService:
    """Computes retrieval Recall@K / MRR and end-to-end LangGraph evaluation scorecards."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        retrieval_service: DocumentRetrievalService | None = None,
        agent_service: FinancialAgentService | None = None,
    ) -> None:
        """Initialize evaluator with session-bound RAG retrieval and LangGraph services."""
        self.session = session
        self.retrieval_service = retrieval_service or DocumentRetrievalService(session)
        self.agent_service = agent_service or FinancialAgentService(session)

    async def evaluate_retrieval(
        self,
        user: User,
        cases: list[RagEvalCase],
    ) -> RagEvalReport:
        """Evaluate hybrid/semantic/keyword retrieval Recall@K, MRR, and section accuracy."""
        results: list[RagEvalCaseResult] = []
        for case in cases:
            search_res = await self.retrieval_service.search_documents(
                user,
                DocumentSearchRequest(
                    query=case.query,
                    mode=case.mode,
                    top_k=case.top_k,
                    rerank=True,
                ),
            )
            expected_docs = set(case.expected_document_ids)
            retrieved_doc_ids: list[uuid.UUID] = []
            seen_docs: set[uuid.UUID] = set()
            for hit in search_res.results:
                if hit.document_id not in seen_docs:
                    seen_docs.add(hit.document_id)
                    retrieved_doc_ids.append(hit.document_id)

            hits_in_expected = sum(1 for doc_id in expected_docs if doc_id in seen_docs)
            recall = hits_in_expected / len(expected_docs) if expected_docs else 0.0

            reciprocal_rank = 0.0
            for rank_idx, doc_id in enumerate(retrieved_doc_ids, start=1):
                if doc_id in expected_docs:
                    reciprocal_rank = 1.0 / rank_idx
                    break

            top_hit = search_res.results[0] if search_res.results else None
            if case.expected_section_types:
                section_match = (
                    top_hit is not None and top_hit.section_type in case.expected_section_types
                )
            else:
                section_match = top_hit is not None

            results.append(
                RagEvalCaseResult(
                    case_id=case.case_id,
                    query=case.query,
                    recall_at_k=round(recall, 4),
                    mrr=round(reciprocal_rank, 4),
                    section_match=section_match,
                    top_hit_doc_id=top_hit.document_id if top_hit else None,
                    top_hit_section=top_hit.section_type if top_hit else None,
                )
            )

        total = len(results)
        return RagEvalReport(
            total_cases=total,
            mean_recall_at_k=round(sum(r.recall_at_k for r in results) / total, 4),
            mean_mrr=round(sum(r.mrr for r in results) / total, 4),
            section_accuracy=round(
                sum(1 for r in results if r.section_match) / total,
                4,
            ),
            case_results=results,
        )

    async def evaluate_agent_cases(
        self,
        user: User,
        cases: list[AgentEvalCase] | None = None,
    ) -> AgentEvalReport:
        """Run end-to-end LangGraph benchmark cases and report precision/recall/pass metrics."""
        ai_rate_limiter.check_and_consume(user_id=user.id, scope="agent_evaluation")
        active_cases = cases if cases is not None else default_agent_eval_cases()
        case_results: list[AgentEvalCaseResult] = []

        for case in active_cases:
            started = time.perf_counter()
            failure_reasons: list[str] = []
            actual_tools: list[str] = []
            actual_intent: str = "error"
            try:
                resp = await self.agent_service.ask(
                    user,
                    AgentQuestionRequest(
                        question=case.question,
                        max_steps=case.max_steps,
                        include_trace=True,
                    ),
                    enforce_rate_limit=False,
                )
                latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                actual_tools = list(resp.used_tools)
                actual_intent = resp.intent
                intent_match = actual_intent == case.expected_intent
                grounding_match = resp.grounded == case.expect_grounded
                clarification_match = resp.needs_clarification == case.expect_clarification

                expected_set = set(case.expected_tools)
                actual_set = set(actual_tools)
                if not expected_set and not actual_set:
                    precision = 1.0
                    recall = 1.0
                else:
                    overlap = len(expected_set & actual_set)
                    precision = overlap / len(actual_set) if actual_set else 0.0
                    recall = overlap / len(expected_set) if expected_set else 1.0

                if case.expected_key_phrases:
                    lowered_answer = resp.answer.lower()
                    matched_phrases = sum(
                        1
                        for phrase in case.expected_key_phrases
                        if phrase.lower() in lowered_answer
                    )
                    phrase_cov = matched_phrases / len(case.expected_key_phrases)
                else:
                    phrase_cov = 1.0

                if not intent_match:
                    failure_reasons.append(
                        f"Expected intent '{case.expected_intent}', got '{actual_intent}'."
                    )
                if not grounding_match:
                    failure_reasons.append(
                        f"Expected grounded={case.expect_grounded}, got {resp.grounded}."
                    )
                if not clarification_match:
                    failure_reasons.append(
                        f"Expected needs_clarification={case.expect_clarification}, "
                        f"got {resp.needs_clarification}."
                    )
                if recall < 1.0:
                    failure_reasons.append(
                        f"Missing expected tools: {sorted(expected_set - actual_set)}."
                    )
                if phrase_cov < 1.0:
                    failure_reasons.append(
                        "Answer missed one or more expected key phrases."
                    )
                passed = not failure_reasons
            except AppError as exc:
                latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                intent_match = False
                grounding_match = False
                clarification_match = False
                precision = 0.0
                recall = 0.0
                phrase_cov = 0.0
                passed = False
                failure_reasons.append(f"Agent raised {exc.error_code}: {exc.message}")

            case_results.append(
                AgentEvalCaseResult(
                    case_id=case.case_id,
                    question=case.question,
                    passed=passed,
                    tool_selection_precision=round(precision, 4),
                    tool_selection_recall=round(recall, 4),
                    intent_match=intent_match,
                    grounding_match=grounding_match,
                    clarification_match=clarification_match,
                    phrase_coverage=round(phrase_cov, 4),
                    latency_ms=latency_ms,
                    actual_intent=actual_intent,
                    actual_tools=actual_tools,
                    failure_reasons=failure_reasons,
                )
            )

        total = len(case_results)
        passed_count = sum(1 for item in case_results if item.passed)
        return AgentEvalReport(
            total_cases=total,
            passed_cases=passed_count,
            pass_rate=round(passed_count / total, 4) if total else 0.0,
            mean_tool_precision=round(
                sum(r.tool_selection_precision for r in case_results) / total, 4
            )
            if total
            else 0.0,
            mean_tool_recall=round(
                sum(r.tool_selection_recall for r in case_results) / total, 4
            )
            if total
            else 0.0,
            mean_phrase_coverage=round(
                sum(r.phrase_coverage for r in case_results) / total, 4
            )
            if total
            else 0.0,
            mean_latency_ms=round(
                sum(r.latency_ms for r in case_results) / total, 2
            )
            if total
            else 0.0,
            case_results=case_results,
        )
