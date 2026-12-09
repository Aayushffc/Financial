"""Pydantic schemas for Phase 5 Batches 1-2 document intelligence, chunking, and retrieval."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.financial_document import (
    DocumentIndexingStatus,
    DocumentSourceOrigin,
    FinancialDocumentType,
)


class TextDocumentIngestRequest(BaseModel):
    """Ingest cleaned or raw unstructured financial text into document intelligence."""

    title: str = Field(min_length=1, max_length=255)
    raw_text: str = Field(min_length=1)
    source_ref: str = Field(min_length=1, max_length=255)
    document_type: FinancialDocumentType | None = None
    source_origin: DocumentSourceOrigin = DocumentSourceOrigin.MANUAL_TEXT
    document_date: datetime | None = None
    account_id: uuid.UUID | None = None
    statement_id: uuid.UUID | None = None
    raw_financial_record_id: uuid.UUID | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    auto_index: bool = True


class PdfDocumentIngestRequest(BaseModel):
    """Parse base64 PDF bytes strictly in memory and ingest clean extracted text."""

    title: str = Field(min_length=1, max_length=255)
    file_name: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1)
    source_ref: str | None = Field(default=None, max_length=255)
    document_type: FinancialDocumentType | None = None
    document_date: datetime | None = None
    account_id: uuid.UUID | None = None
    statement_id: uuid.UUID | None = None
    password: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    auto_index: bool = True


class DocumentChunkResponse(BaseModel):
    """Serialized section chunk stored for retrieval."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_id: uuid.UUID
    chunk_index: int
    section_type: str
    page_number: int | None = None
    chunk_text: str
    token_count: int
    chunk_hash: str
    has_embedding: bool = False
    chunk_metadata: dict[str, Any] = Field(default_factory=dict)


class FinancialDocumentResponse(BaseModel):
    """Serialized FinancialDocument metadata and extracted text summary."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    account_id: uuid.UUID | None = None
    statement_id: uuid.UUID | None = None
    raw_financial_record_id: uuid.UUID | None = None
    document_type: FinancialDocumentType
    source_origin: DocumentSourceOrigin
    title: str
    document_date: datetime | None = None
    source_ref: str
    content_hash: str
    clean_text: str
    page_count: int | None = None
    indexing_status: DocumentIndexingStatus
    embedding_model: str | None = None
    embedding_version: str | None = None
    chunk_count: int
    doc_metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime
    chunks: list[DocumentChunkResponse] = Field(default_factory=list)


class FinancialDocumentIngestResponse(BaseModel):
    """Outcome of document ingestion and optional chunking/embedding."""

    document: FinancialDocumentResponse | None = None
    skipped: bool = False
    skip_reason: str | None = None
    unchanged: bool = False
    embedded_chunks: int = 0


class FinancialDocumentListResponse(BaseModel):
    """Paginated list of user FinancialDocuments."""

    items: list[FinancialDocumentResponse]
    total: int
    limit: int
    offset: int


class EmbedDocumentRequest(BaseModel):
    """Options for chunking and embedding a stored FinancialDocument."""

    force: bool = False


class EmbedDocumentResponse(BaseModel):
    """Summary of document chunk embedding execution."""

    document_id: uuid.UUID
    indexing_status: DocumentIndexingStatus
    chunk_count: int
    embedded_chunks: int
    skipped_unchanged: bool
    embedding_model: str | None = None
    embedding_version: str | None = None


class DocumentSearchRequest(BaseModel):
    """Query and filter options for semantic, keyword, or hybrid document retrieval."""

    query: str = Field(min_length=1, max_length=1000)
    mode: Literal["hybrid", "semantic", "keyword"] = "hybrid"
    top_k: int = Field(default=6, ge=1, le=50)
    min_similarity: float = Field(default=0.25, ge=0.0, le=1.0)
    rerank: bool = True
    document_ids: list[uuid.UUID] | None = None
    document_types: list[FinancialDocumentType] | None = None
    section_types: list[str] | None = None
    account_id: uuid.UUID | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None


class RetrievedChunk(BaseModel):
    """Single retrieved chunk paired with originating document provenance and scores."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    document_type: FinancialDocumentType
    source_origin: DocumentSourceOrigin
    document_date: datetime | None = None
    chunk_index: int
    section_type: str
    page_number: int | None = None
    chunk_text: str
    token_count: int
    semantic_score: float | None = None
    keyword_score: float | None = None
    hybrid_score: float
    rerank_score: float | None = None
    chunk_metadata: dict[str, Any] = Field(default_factory=dict)


class DocumentSearchResponse(BaseModel):
    """Retrieval results returned by semantic, keyword, or hybrid search."""

    query: str
    mode: str
    total_hits: int
    results: list[RetrievedChunk]


class DocumentCitation(BaseModel):
    """Traceable citation linking an evidence snippet back to document page and section."""

    citation_label: str
    document_id: uuid.UUID
    document_title: str
    document_type: FinancialDocumentType
    source_origin: DocumentSourceOrigin
    document_date: datetime | None = None
    chunk_id: uuid.UUID
    chunk_index: int
    section_type: str
    page_number: int | None = None
    excerpt: str
    relevance_score: float


class DocumentQueryRequest(BaseModel):
    """Request for document retrieval, citations, and optional grounded Q&A synthesis."""

    question: str = Field(min_length=1, max_length=1000)
    mode: Literal["hybrid", "semantic", "keyword"] = "hybrid"
    top_k: int = Field(default=6, ge=1, le=20)
    min_similarity: float = Field(default=0.25, ge=0.0, le=1.0)
    rerank: bool = True
    generate_answer: bool = False
    document_ids: list[uuid.UUID] | None = None
    document_types: list[FinancialDocumentType] | None = None
    section_types: list[str] | None = None
    account_id: uuid.UUID | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None


class DocumentQueryResponse(BaseModel):
    """Evidence-backed RAG response with citations and explicit ledger-boundary note."""

    question: str
    mode: str
    reranked: bool
    evidence: list[RetrievedChunk]
    citations: list[DocumentCitation]
    answer: str | None = None
    answer_generated: bool = False
    sufficient_evidence: bool = False
    used_citation_labels: list[str] = Field(default_factory=list)
    evidence_boundary_note: str


class RagBatchPromoteRequest(BaseModel):
    """Options for selectively promoting high-signal emails into searchable RAG documents."""

    limit: int = Field(default=100, ge=1, le=500)
    auto_index: bool = True


class RagBatchPromoteResponse(BaseModel):
    """Summary of selective batch promotion from synced Gmail records to RAG documents."""

    scanned: int
    promoted: int
    unchanged: int
    skipped_noise: int
    embedded_chunks: int
    documents: list[FinancialDocumentResponse] = Field(default_factory=list)


class EmailAttachmentDocumentItem(BaseModel):
    """Synced email attachment entry eligible for on-demand in-memory RAG indexing."""

    id: uuid.UUID
    raw_financial_record_id: uuid.UUID
    filename: str
    mime_type: str
    file_size: int
    is_password_protected: bool
    password_hint: str | None = None
    processing_status: str
    error_message: str | None = None
    email_subject: str | None = None
    email_sender: str | None = None
    email_classification: str | None = None
    received_at: datetime | None = None
    created_at: datetime


class EmailAttachmentDocumentListResponse(BaseModel):
    """Paginated list of synced email attachments."""

    items: list[EmailAttachmentDocumentItem]
    total: int
    limit: int
    offset: int


class EmailAttachmentIngestRequest(BaseModel):
    """Options for fetching a Gmail attachment in memory and indexing it for RAG."""

    password: str | None = None
    account_id: uuid.UUID | None = None
    document_type: FinancialDocumentType | None = None
    auto_index: bool = True
