"""Pydantic schemas for Phase 5 Batches 5-6 LangGraph Agent and Conversational Intelligence."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.conversation import MessageRole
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


class TokenUsageSummary(BaseModel):
    """Input, output, and total LLM token usage across an agent run."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


class AgentAnswerResponse(BaseModel):
    """Grounded assistant answer combining SQL ledger facts and document RAG citations."""

    question: str
    answer: str
    intent: Literal["sql_ledger", "document_rag", "hybrid", "general"]
    grounded: bool
    confidence: Literal["high", "medium", "low"]
    needs_clarification: bool = False
    clarification_questions: list[str] = Field(default_factory=list)
    used_tools: list[str] = Field(default_factory=list)
    tool_calls_count: int = 0
    sources: list[str] = Field(default_factory=list)
    citations: list[DocumentCitation] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    trace: list[AgentToolTraceItem] = Field(default_factory=list)
    token_usage: TokenUsageSummary = Field(default_factory=TokenUsageSummary)
    generated_at: datetime


class ConversationCreateRequest(BaseModel):
    """Create a new persistent FinSight assistant conversation."""

    title: str | None = Field(default=None, min_length=1, max_length=200)


class ConversationMessageResponse(BaseModel):
    """Serialized conversation turn persisted in PostgreSQL."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversation_id: uuid.UUID
    role: MessageRole
    content: str
    intent: str | None = None
    grounded: bool = False
    confidence: str | None = None
    needs_clarification: bool = False
    clarification_questions: list[str] = Field(default_factory=list)
    used_tools: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    trace: list[dict[str, Any]] = Field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    created_at: datetime


class ConversationResponse(BaseModel):
    """Serialized persistent assistant conversation with optional message history."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    is_archived: bool
    last_message_at: datetime | None = None
    context_summary: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime
    messages: list[ConversationMessageResponse] = Field(default_factory=list)


class ConversationListResponse(BaseModel):
    """Paginated list of user assistant conversations."""

    items: list[ConversationResponse]
    total: int
    limit: int
    offset: int


class ConversationChatRequest(BaseModel):
    """Multi-turn chat turn bound to an existing or newly created conversation."""

    question: str = Field(min_length=1, max_length=2000)
    conversation_id: uuid.UUID | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    max_steps: int = Field(default=5, ge=1, le=8)
    include_trace: bool = True


class ConversationTurnResponse(BaseModel):
    """Result of one multi-turn conversational interaction with persistence metadata."""

    conversation_id: uuid.UUID
    conversation_title: str
    history_turns_used: int
    user_message: ConversationMessageResponse
    assistant_message: ConversationMessageResponse
    agent_response: AgentAnswerResponse
