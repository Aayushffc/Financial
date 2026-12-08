"""API endpoints for Financial Document Intelligence, Gemini embeddings, and hybrid search."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import CurrentUser, DbSession
from app.models.financial_document import DocumentIndexingStatus, FinancialDocumentType
from app.modules.rag.document_service import DocumentIntelligenceService
from app.modules.rag.embedding_service import DocumentEmbeddingService
from app.modules.rag.retrieval_service import DocumentRetrievalService
from app.modules.rag.schemas import (
    DocumentQueryRequest,
    DocumentQueryResponse,
    DocumentSearchRequest,
    DocumentSearchResponse,
    EmbedDocumentRequest,
    EmbedDocumentResponse,
    FinancialDocumentIngestResponse,
    FinancialDocumentListResponse,
    FinancialDocumentResponse,
    PdfDocumentIngestRequest,
    RagBatchPromoteRequest,
    RagBatchPromoteResponse,
    TextDocumentIngestRequest,
)
from app.modules.rag.service import FinancialRagService

router = APIRouter()


def get_embedding_service(session: DbSession) -> DocumentEmbeddingService:
    """Provide a DocumentEmbeddingService bound to the active request DB session."""
    return DocumentEmbeddingService(session)


def get_document_service(session: DbSession) -> DocumentIntelligenceService:
    """Provide a DocumentIntelligenceService wired with chunking and embedding."""
    embedding_svc = DocumentEmbeddingService(session)
    return DocumentIntelligenceService(session, embedding_service=embedding_svc)


def get_retrieval_service(session: DbSession) -> DocumentRetrievalService:
    """Provide a DocumentRetrievalService bound to the active request DB session."""
    return DocumentRetrievalService(session)


def get_rag_service(session: DbSession) -> FinancialRagService:
    """Provide a FinancialRagService bound to the active request DB session."""
    return FinancialRagService(session)


EmbeddingServiceDep = Annotated[DocumentEmbeddingService, Depends(get_embedding_service)]
DocumentServiceDep = Annotated[DocumentIntelligenceService, Depends(get_document_service)]
RetrievalServiceDep = Annotated[DocumentRetrievalService, Depends(get_retrieval_service)]
RagServiceDep = Annotated[FinancialRagService, Depends(get_rag_service)]


@router.get(
    "",
    response_model=FinancialDocumentListResponse,
    summary="List processed financial documents",
)
async def list_documents(
    current_user: CurrentUser,
    service: DocumentServiceDep,
    document_type: Annotated[FinancialDocumentType | None, Query()] = None,
    indexing_status: Annotated[DocumentIndexingStatus | None, Query()] = None,
    account_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> FinancialDocumentListResponse:
    """List cleaned financial text documents owned by the authenticated user."""
    return await service.list_documents(
        current_user,
        document_type=document_type,
        indexing_status=indexing_status,
        account_id=account_id,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/ingest-text",
    response_model=FinancialDocumentIngestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Ingest financial email, receipt, or notice text into RAG index",
)
async def ingest_text_document(
    payload: TextDocumentIngestRequest,
    current_user: CurrentUser,
    service: DocumentServiceDep,
) -> FinancialDocumentIngestResponse:
    """Clean, filter OTPs, chunk, and optionally embed financial text."""
    return await service.ingest_text_document(current_user, payload)


@router.post(
    "/ingest-pdf",
    response_model=FinancialDocumentIngestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Extract text from base64 PDF in memory without storing the PDF file",
)
async def ingest_pdf_document(
    payload: PdfDocumentIngestRequest,
    current_user: CurrentUser,
    service: DocumentServiceDep,
) -> FinancialDocumentIngestResponse:
    """Parse PDF bytes in memory via pypdf, index clean text chunks, and discard raw PDF."""
    return await service.ingest_pdf_document(current_user, payload)


@router.post(
    "/promote-batch",
    response_model=RagBatchPromoteResponse,
    summary="Selectively promote high-signal Gmail statements, bills & notices to RAG",
)
async def promote_high_signal_documents_batch(
    payload: RagBatchPromoteRequest,
    current_user: CurrentUser,
    service: DocumentServiceDep,
) -> RagBatchPromoteResponse:
    """Filter high-signal financial emails, skip OTPs/noise, and index into RAG."""
    return await service.promote_high_signal_records_batch(current_user, payload)


@router.post(
    "/ingest-raw-record/{raw_record_id}",
    response_model=FinancialDocumentIngestResponse,
    summary="Promote a stored RawFinancialRecord into a searchable FinancialDocument",
)
async def ingest_raw_financial_record(
    raw_record_id: uuid.UUID,
    current_user: CurrentUser,
    service: DocumentServiceDep,
    auto_index: Annotated[bool, Query()] = True,
) -> FinancialDocumentIngestResponse:
    """Transform an ingested financial email into clean chunks while skipping OTPs/noise."""
    return await service.ingest_raw_record(
        current_user,
        raw_record_id,
        auto_index=auto_index,
    )


@router.post(
    "/search",
    response_model=DocumentSearchResponse,
    summary="Search user financial document chunks via pgvector semantic, FTS, or hybrid RRF",
)
async def search_financial_documents(
    payload: DocumentSearchRequest,
    current_user: CurrentUser,
    service: RetrievalServiceDep,
) -> DocumentSearchResponse:
    """Retrieve matching chunks strictly isolated to the authenticated user."""
    return await service.search_documents(current_user, payload)


@router.post(
    "/query",
    response_model=DocumentQueryResponse,
    summary="Query financial documents with citations and optional grounded RAG answer",
)
async def query_financial_documents(
    payload: DocumentQueryRequest,
    current_user: CurrentUser,
    service: RagServiceDep,
) -> DocumentQueryResponse:
    """Retrieve reranked evidence with page/section citations and optional LLM Q&A."""
    return await service.query_documents(current_user, payload)


@router.get(
    "/{document_id}",
    response_model=FinancialDocumentResponse,
    summary="Get a processed financial document and its section chunks",
)
async def get_document(
    document_id: uuid.UUID,
    current_user: CurrentUser,
    service: DocumentServiceDep,
) -> FinancialDocumentResponse:
    """Retrieve a single processed financial document and its chunks."""
    return await service.get_document(current_user, document_id)


@router.post(
    "/{document_id}/embed",
    response_model=EmbedDocumentResponse,
    summary="Chunk and embed a stored financial document using Gemini pgvector",
)
async def embed_document(
    document_id: uuid.UUID,
    current_user: CurrentUser,
    service: EmbeddingServiceDep,
    payload: EmbedDocumentRequest | None = None,
) -> EmbedDocumentResponse:
    """Generate Gemini embeddings for document chunks, skipping unchanged documents."""
    return await service.embed_document(
        current_user,
        document_id,
        force=payload.force if payload is not None else False,
    )
