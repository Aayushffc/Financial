"""Pydantic schemas for Phase 5 Batch 8 RAG and LangGraph Agent Evaluation."""

import uuid
from typing import Literal

from pydantic import BaseModel, Field


class RagEvalCase(BaseModel):
    """Single ground-truth retrieval benchmark query."""

    case_id: str = Field(min_length=1, max_length=64)
    query: str = Field(min_length=1, max_length=1000)
    expected_document_ids: list[uuid.UUID] = Field(min_length=1)
    expected_section_types: list[str] = Field(default_factory=list)
    mode: Literal["hybrid", "semantic", "keyword"] = "hybrid"
    top_k: int = Field(default=5, ge=1, le=20)


class RagEvalRequest(BaseModel):
    """Run retrieval quality evaluation across one or more ground-truth queries."""

    cases: list[RagEvalCase] = Field(min_length=1, max_length=50)


class RagEvalCaseResult(BaseModel):
    """Per-case retrieval quality metrics."""

    case_id: str
    query: str
    recall_at_k: float
    mrr: float
    section_match: bool
    top_hit_doc_id: uuid.UUID | None = None
    top_hit_section: str | None = None


class RagEvalReport(BaseModel):
    """Aggregated retrieval quality report."""

    total_cases: int
    mean_recall_at_k: float
    mean_mrr: float
    section_accuracy: float
    case_results: list[RagEvalCaseResult]


class AgentEvalCase(BaseModel):
    """Single end-to-end LangGraph assistant evaluation scenario."""

    case_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=2000)
    expected_intent: Literal["sql_ledger", "document_rag", "hybrid", "general"]
    expected_tools: list[str] = Field(default_factory=list)
    expected_key_phrases: list[str] = Field(default_factory=list)
    expect_grounded: bool = True
    expect_clarification: bool = False
    max_steps: int = Field(default=4, ge=1, le=8)


class AgentEvalSuiteRequest(BaseModel):
    """Execute evaluation cases (defaults to curated benchmark suite when omitted)."""

    cases: list[AgentEvalCase] | None = None


class AgentEvalCaseResult(BaseModel):
    """Detailed accuracy, tool-selection, grounding, and latency metrics per test case."""

    case_id: str
    question: str
    passed: bool
    tool_selection_precision: float
    tool_selection_recall: float
    intent_match: bool
    grounding_match: bool
    clarification_match: bool
    phrase_coverage: float
    latency_ms: float
    actual_intent: str
    actual_tools: list[str]
    failure_reasons: list[str] = Field(default_factory=list)


class AgentEvalReport(BaseModel):
    """Aggregated LangGraph agent reliability and accuracy report."""

    total_cases: int
    passed_cases: int
    pass_rate: float
    mean_tool_precision: float
    mean_tool_recall: float
    mean_phrase_coverage: float
    mean_latency_ms: float
    case_results: list[AgentEvalCaseResult]
