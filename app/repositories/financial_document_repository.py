"""Repositories for FinancialDocument persistence and pgvector + FTS hybrid chunk search."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.financial_document import (
    DocumentChunk,
    DocumentIndexingStatus,
    FinancialDocument,
    FinancialDocumentType,
)
from app.repositories.base import BaseRepository


class FinancialDocumentRepository(BaseRepository[FinancialDocument]):
    """Data-access layer for processed ``FinancialDocument`` records."""

    model = FinancialDocument

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_id_for_user(
        self,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_chunks: bool = True,
    ) -> FinancialDocument | None:
        """Fetch a FinancialDocument scoped strictly to ``user_id``."""
        stmt = select(FinancialDocument).where(
            FinancialDocument.id == document_id,
            FinancialDocument.user_id == user_id,
        )
        if include_chunks:
            stmt = stmt.options(selectinload(FinancialDocument.chunks))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_source_ref(
        self,
        user_id: uuid.UUID,
        source_ref: str,
        *,
        include_chunks: bool = False,
    ) -> FinancialDocument | None:
        """Look up an existing document by unique ``(user_id, source_ref)``."""
        stmt = select(FinancialDocument).where(
            FinancialDocument.user_id == user_id,
            FinancialDocument.source_ref == source_ref,
        )
        if include_chunks:
            stmt = stmt.options(selectinload(FinancialDocument.chunks))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        document_type: FinancialDocumentType | None = None,
        indexing_status: DocumentIndexingStatus | None = None,
        account_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[FinancialDocument], int]:
        """List FinancialDocuments owned by ``user_id`` with optional filters."""
        filters = [FinancialDocument.user_id == user_id]
        if document_type is not None:
            filters.append(FinancialDocument.document_type == document_type)
        if indexing_status is not None:
            filters.append(FinancialDocument.indexing_status == indexing_status)
        if account_id is not None:
            filters.append(FinancialDocument.account_id == account_id)

        count_stmt = select(func.count()).select_from(FinancialDocument).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar_one() or 0

        stmt = (
            select(FinancialDocument)
            .where(*filters)
            .order_by(FinancialDocument.document_date.desc(), FinancialDocument.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all()), total


class DocumentChunkRepository(BaseRepository[DocumentChunk]):
    """Data-access layer for section chunks, pgvector similarity, and FTS search."""

    model = DocumentChunk

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def list_by_document(
        self,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> list[DocumentChunk]:
        """Return ordered chunks belonging to one user document."""
        stmt = (
            select(DocumentChunk)
            .where(
                DocumentChunk.document_id == document_id,
                DocumentChunk.user_id == user_id,
            )
            .order_by(DocumentChunk.chunk_index.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def delete_by_document(
        self,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> None:
        """Delete existing chunks for a document before re-chunking."""
        await self.session.execute(
            sa_delete(DocumentChunk).where(
                DocumentChunk.document_id == document_id,
                DocumentChunk.user_id == user_id,
            )
        )
        await self.session.flush()

    def _build_chunk_filters(
        self,
        user_id: uuid.UUID,
        *,
        document_ids: list[uuid.UUID] | None = None,
        document_types: list[FinancialDocumentType] | None = None,
        section_types: list[str] | None = None,
        account_id: uuid.UUID | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
    ) -> list[Any]:
        """Build common tenant-isolated filters across DocumentChunk + FinancialDocument."""
        filters: list[Any] = [
            DocumentChunk.user_id == user_id,
            FinancialDocument.user_id == user_id,
        ]
        if document_ids:
            filters.append(DocumentChunk.document_id.in_(document_ids))
        if document_types:
            filters.append(FinancialDocument.document_type.in_(document_types))
        if section_types:
            filters.append(DocumentChunk.section_type.in_(section_types))
        if account_id is not None:
            filters.append(FinancialDocument.account_id == account_id)
        if start_at is not None:
            filters.append(FinancialDocument.document_date >= start_at)
        if end_at is not None:
            filters.append(FinancialDocument.document_date <= end_at)
        return filters

    async def semantic_search(
        self,
        user_id: uuid.UUID,
        *,
        query_embedding: list[float],
        top_k: int = 10,
        min_similarity: float = 0.0,
        document_ids: list[uuid.UUID] | None = None,
        document_types: list[FinancialDocumentType] | None = None,
        section_types: list[str] | None = None,
        account_id: uuid.UUID | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
    ) -> list[tuple[DocumentChunk, FinancialDocument, float]]:
        """Retrieve top-K chunks ordered by pgvector cosine similarity."""
        similarity_expr = (
            1.0 - DocumentChunk.embedding.cosine_distance(query_embedding)
        ).label("similarity")

        filters = self._build_chunk_filters(
            user_id,
            document_ids=document_ids,
            document_types=document_types,
            section_types=section_types,
            account_id=account_id,
            start_at=start_at,
            end_at=end_at,
        )
        filters.append(DocumentChunk.embedding.is_not(None))
        if min_similarity > 0.0:
            filters.append(similarity_expr >= min_similarity)

        stmt = (
            select(DocumentChunk, FinancialDocument, similarity_expr)
            .join(FinancialDocument, DocumentChunk.document_id == FinancialDocument.id)
            .where(*filters)
            .order_by(DocumentChunk.embedding.cosine_distance(query_embedding).asc())
            .limit(top_k)
        )
        result = await self.session.execute(stmt)
        return [(row[0], row[1], float(row[2])) for row in result.all()]

    async def keyword_search(
        self,
        user_id: uuid.UUID,
        *,
        query_text: str,
        top_k: int = 10,
        document_ids: list[uuid.UUID] | None = None,
        document_types: list[FinancialDocumentType] | None = None,
        section_types: list[str] | None = None,
        account_id: uuid.UUID | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
    ) -> list[tuple[DocumentChunk, FinancialDocument, float]]:
        """Retrieve top-K chunks using PostgreSQL full-text search ranking."""
        ts_vector = func.to_tsvector("english", DocumentChunk.chunk_text)
        ts_query = func.websearch_to_tsquery("english", query_text)
        rank_expr = func.ts_rank_cd(ts_vector, ts_query).label("fts_rank")

        filters = self._build_chunk_filters(
            user_id,
            document_ids=document_ids,
            document_types=document_types,
            section_types=section_types,
            account_id=account_id,
            start_at=start_at,
            end_at=end_at,
        )
        filters.append(ts_vector.op("@@")(ts_query))

        stmt = (
            select(DocumentChunk, FinancialDocument, rank_expr)
            .join(FinancialDocument, DocumentChunk.document_id == FinancialDocument.id)
            .where(*filters)
            .order_by(rank_expr.desc(), DocumentChunk.chunk_index.asc())
            .limit(top_k)
        )
        result = await self.session.execute(stmt)
        return [(row[0], row[1], float(row[2])) for row in result.all()]
