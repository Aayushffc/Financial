"""Batch 2 Hybrid Retrieval Service combining pgvector cosine similarity and PostgreSQL FTS."""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ExternalServiceError
from app.infra.llm.embeddings import GeminiEmbeddingClient
from app.models.financial_document import DocumentChunk, FinancialDocument
from app.models.user import User
from app.modules.rag.reranking_service import RerankService
from app.modules.rag.schemas import (
    DocumentSearchRequest,
    DocumentSearchResponse,
    RetrievedChunk,
)
from app.repositories.financial_document_repository import DocumentChunkRepository

_RRF_K = 60.0


@dataclass(slots=True)
class _FusedHit:
    """Internal accumulator for reciprocal rank fusion of vector + keyword search hits."""

    chunk: DocumentChunk
    doc: FinancialDocument
    semantic_score: float | None
    keyword_score: float | None
    hybrid_score: float


def _sort_key_hybrid_score(item: _FusedHit) -> float:
    """Typed sort key for ordering fused hybrid retrieval hits."""
    return item.hybrid_score


def fuse_hybrid_results(
    *,
    semantic_hits: list[tuple[DocumentChunk, FinancialDocument, float]],
    keyword_hits: list[tuple[DocumentChunk, FinancialDocument, float]],
    top_k: int,
    semantic_weight: float = 0.65,
    keyword_weight: float = 0.35,
) -> list[RetrievedChunk]:
    """Combine semantic and FTS ranked hits via weighted Reciprocal Rank Fusion (RRF)."""
    entries: dict[uuid.UUID, _FusedHit] = {}

    for rank_idx, (chunk, doc, sem_score) in enumerate(semantic_hits, start=1):
        rrf = semantic_weight / (_RRF_K + rank_idx)
        entries[chunk.id] = _FusedHit(
            chunk=chunk,
            doc=doc,
            semantic_score=round(sem_score, 4),
            keyword_score=None,
            hybrid_score=rrf,
        )

    for rank_idx, (chunk, doc, kw_score) in enumerate(keyword_hits, start=1):
        rrf = keyword_weight / (_RRF_K + rank_idx)
        if chunk.id in entries:
            existing = entries[chunk.id]
            existing.keyword_score = round(kw_score, 4)
            existing.hybrid_score += rrf
        else:
            entries[chunk.id] = _FusedHit(
                chunk=chunk,
                doc=doc,
                semantic_score=None,
                keyword_score=round(kw_score, 4),
                hybrid_score=rrf,
            )

    sorted_values = sorted(
        entries.values(),
        key=_sort_key_hybrid_score,
        reverse=True,
    )[:top_k]

    return [
        RetrievedChunk(
            chunk_id=item.chunk.id,
            document_id=item.doc.id,
            document_title=item.doc.title,
            document_type=item.doc.document_type,
            source_origin=item.doc.source_origin,
            document_date=item.doc.document_date,
            chunk_index=item.chunk.chunk_index,
            section_type=item.chunk.section_type,
            page_number=item.chunk.page_number,
            chunk_text=item.chunk.chunk_text,
            token_count=item.chunk.token_count,
            semantic_score=item.semantic_score,
            keyword_score=item.keyword_score,
            hybrid_score=round(item.hybrid_score, 6),
            chunk_metadata=item.chunk.chunk_metadata,
        )
        for item in sorted_values
    ]


class DocumentRetrievalService:
    """Executes tenant-isolated semantic, keyword, and hybrid pgvector+FTS searches."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        embedding_client: GeminiEmbeddingClient | None = None,
        rerank_service: RerankService | None = None,
    ) -> None:
        """Initialize retrieval service with chunk repo, embedder, and reranker."""
        self.session = session
        self.chunk_repo = DocumentChunkRepository(session)
        self.embedding_client = embedding_client or GeminiEmbeddingClient()
        self.rerank_service = rerank_service or RerankService()

    async def search_documents(
        self,
        user: User,
        payload: DocumentSearchRequest,
    ) -> DocumentSearchResponse:
        """Retrieve relevant document chunks scoped strictly to ``user.id``."""
        candidate_pool = min(max(payload.top_k * 3, 15), 60)
        semantic_hits: list[tuple[DocumentChunk, FinancialDocument, float]] = []
        keyword_hits: list[tuple[DocumentChunk, FinancialDocument, float]] = []

        if payload.mode in ("semantic", "hybrid"):
            if payload.mode == "semantic" and not self.embedding_client.is_configured:
                raise ExternalServiceError("Gemini API key is required for semantic search.")
            if self.embedding_client.is_configured:
                try:
                    query_vec = await self.embedding_client.embed_query(payload.query)
                    semantic_hits = await self.chunk_repo.semantic_search(
                        user.id,
                        query_embedding=query_vec,
                        top_k=candidate_pool,
                        min_similarity=payload.min_similarity,
                        document_ids=payload.document_ids,
                        document_types=payload.document_types,
                        section_types=payload.section_types,
                        account_id=payload.account_id,
                        start_at=payload.start_at,
                        end_at=payload.end_at,
                    )
                except ExternalServiceError:
                    if payload.mode == "semantic":
                        raise

        if payload.mode in ("keyword", "hybrid"):
            keyword_hits = await self.chunk_repo.keyword_search(
                user.id,
                query_text=payload.query,
                top_k=candidate_pool,
                document_ids=payload.document_ids,
                document_types=payload.document_types,
                section_types=payload.section_types,
                account_id=payload.account_id,
                start_at=payload.start_at,
                end_at=payload.end_at,
            )

        fusion_limit = candidate_pool if payload.rerank else payload.top_k
        if payload.mode == "semantic":
            fused = fuse_hybrid_results(
                semantic_hits=semantic_hits,
                keyword_hits=[],
                top_k=fusion_limit,
                semantic_weight=1.0,
                keyword_weight=0.0,
            )
        elif payload.mode == "keyword":
            fused = fuse_hybrid_results(
                semantic_hits=[],
                keyword_hits=keyword_hits,
                top_k=fusion_limit,
                semantic_weight=0.0,
                keyword_weight=1.0,
            )
        else:
            fused = fuse_hybrid_results(
                semantic_hits=semantic_hits,
                keyword_hits=keyword_hits,
                top_k=fusion_limit,
            )

        results = (
            self.rerank_service.rerank(
                query=payload.query,
                chunks=fused,
                top_k=payload.top_k,
            )
            if payload.rerank
            else fused[: payload.top_k]
        )

        return DocumentSearchResponse(
            query=payload.query,
            mode=payload.mode,
            total_hits=len(results),
            results=results,
        )
