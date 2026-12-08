"""Pydantic schemas for Phase 5 Batch 5 LangGraph Financial Assistant orchestration."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.modules.rag.schemas import DocumentCitation


class AgentQuestionRequest(BaseModel):
    """Natural-language financial question routed through the LangGraph agent."""

    question: str = Field(min_length=1, max_length=2000)
    max_steps: int = Field(default=5, ge=1, le=8)
    include_trace: bool = True


class AgentToolTraceItem(BaseModel):
    """Structured execution record for one tool call during LangGraph orchestration."""

    step: int
    tool_name: str
    data_source: Literal["sql_ledger", "document_rag", "unknown"]
    arguments: dict[str, Any] = Field(default_factory=dict)
    source_summary: str
    warnings: list[str] = Field(default_factory=list)
    success: bool
    error: str | None = None


class AgentAnswerResponse(BaseModel):
    """Grounded assistant answer combining SQL ledger facts and document RAG citations."""

    question: str
    answer: str
    intent: Literal["sql_ledger", "document_rag", "hybrid", "general"]
    grounded: bool
    confidence: Literal["high", "medium", "low"]
    used_tools: list[str] = Field(default_factory=list)
    tool_calls_count: int = 0
    sources: list[str] = Field(default_factory=list)
    citations: list[DocumentCitation] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    trace: list[AgentToolTraceItem] = Field(default_factory=list)
    generated_at: datetime
