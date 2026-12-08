"""Batch 2 Embedding Service: chunking documents and indexing pgvector embeddings."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ExternalServiceError, NotFoundError
from app.infra.llm.embeddings import GeminiEmbeddingClient
from app.models.financial_document import (
    DocumentChunk,
    DocumentIndexingStatus,
    FinancialDocument,
)
from app.models.user import User
from app.modules.rag.chunking_service import chunk_document_text
from app.modules.rag.schemas import EmbedDocumentResponse
from app.repositories.financial_document_repository import (
    DocumentChunkRepository,
    FinancialDocumentRepository,
)


class DocumentEmbeddingService:
    """Chunks documents and generates Gemini pgvector embeddings without redundant work."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        embedding_client: GeminiEmbeddingClient | None = None,
    ) -> None:
        """Initialize embedding service with repositories and GeminiEmbeddingClient."""
        self.session = session
        self.doc_repo = FinancialDocumentRepository(session)
        self.chunk_repo = DocumentChunkRepository(session)
        self.embedding_client = embedding_client or GeminiEmbeddingClient()

    async def embed_document(
        self,
        user: User,
        document_id: uuid.UUID,
        *,
        force: bool = False,
        raise_on_provider_error: bool = False,
    ) -> EmbedDocumentResponse:
        """Chunk a document and embed chunks via Gemini, skipping unchanged documents."""
        doc: FinancialDocument | None = await self.doc_repo.get_by_id_for_user(
            document_id,
            user.id,
            include_chunks=True,
        )
        if doc is None:
            raise NotFoundError("Financial document not found")

        model_name = self.embedding_client.model
        model_version = self.embedding_client.embedding_version

        if (
            not force
            and doc.indexing_status == DocumentIndexingStatus.EMBEDDED
            and doc.embedding_model == model_name
            and doc.embedding_version == model_version
            and doc.chunk_count > 0
        ):
            return EmbedDocumentResponse(
                document_id=doc.id,
                indexing_status=doc.indexing_status,
                chunk_count=doc.chunk_count,
                embedded_chunks=0,
                skipped_unchanged=True,
                embedding_model=doc.embedding_model,
                embedding_version=doc.embedding_version,
            )

        drafts = chunk_document_text(
            doc.clean_text,
            document_type=doc.document_type,
        )
        await self.chunk_repo.delete_by_document(doc.id, user.id)
        chunks: list[DocumentChunk] = []
        for draft in drafts:
            chunk = DocumentChunk(
                user_id=user.id,
                document_id=doc.id,
                chunk_index=draft.chunk_index,
                section_type=draft.section_type,
                page_number=draft.page_number,
                chunk_text=draft.chunk_text,
                token_count=draft.token_count,
                chunk_hash=draft.chunk_hash,
                chunk_metadata=draft.metadata,
                embedding=None,
            )
            await self.chunk_repo.add(chunk)
            chunks.append(chunk)

        doc.chunk_count = len(chunks)
        doc.chunks = chunks

        if not chunks:
            doc.indexing_status = DocumentIndexingStatus.SKIPPED
            await self.doc_repo.flush()
            await self.doc_repo.refresh(doc, attribute_names=["updated_at"])
            return EmbedDocumentResponse(
                document_id=doc.id,
                indexing_status=doc.indexing_status,
                chunk_count=0,
                embedded_chunks=0,
                skipped_unchanged=False,
            )

        if not self.embedding_client.is_configured:
            doc.indexing_status = DocumentIndexingStatus.CHUNKED
            await self.doc_repo.flush()
            await self.doc_repo.refresh(doc, attribute_names=["updated_at"])
            if raise_on_provider_error:
                raise ExternalServiceError("Gemini API key is not configured.")
            return EmbedDocumentResponse(
                document_id=doc.id,
                indexing_status=doc.indexing_status,
                chunk_count=len(chunks),
                embedded_chunks=0,
                skipped_unchanged=False,
            )

        try:
            vectors = await self.embedding_client.embed_documents(
                [c.chunk_text for c in chunks],
                titles=[f"{doc.title} ({c.section_type})" for c in chunks],
            )
        except ExternalServiceError:
            doc.indexing_status = DocumentIndexingStatus.FAILED
            await self.doc_repo.flush()
            await self.doc_repo.refresh(doc, attribute_names=["updated_at"])
            if raise_on_provider_error:
                raise
            return EmbedDocumentResponse(
                document_id=doc.id,
                indexing_status=doc.indexing_status,
                chunk_count=len(chunks),
                embedded_chunks=0,
                skipped_unchanged=False,
            )

        for chunk, vec in zip(chunks, vectors, strict=True):
            chunk.embedding = vec
        await self.chunk_repo.flush()

        doc.indexing_status = DocumentIndexingStatus.EMBEDDED
        doc.embedding_model = model_name
        doc.embedding_version = model_version
        await self.doc_repo.flush()
        await self.doc_repo.refresh(doc, attribute_names=["updated_at"])

        return EmbedDocumentResponse(
            document_id=doc.id,
            indexing_status=doc.indexing_status,
            chunk_count=len(chunks),
            embedded_chunks=len(chunks),
            skipped_unchanged=False,
            embedding_model=model_name,
            embedding_version=model_version,
        )
