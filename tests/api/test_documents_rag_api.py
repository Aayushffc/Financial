"""API tests for Phase 5 Batches 1-2 document ingestion, embedding, and hybrid search."""

import base64
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.documents import (
    get_document_service,
    get_embedding_service,
    get_rag_service,
    get_retrieval_service,
)
from app.main import app
from app.models.financial_document import (
    DocumentChunk,
    DocumentIndexingStatus,
    FinancialDocument,
    FinancialDocumentType,
)
from app.models.user import User
from app.modules.rag.document_service import DocumentIntelligenceService
from app.modules.rag.embedding_service import DocumentEmbeddingService
from app.modules.rag.retrieval_service import DocumentRetrievalService
from app.modules.rag.service import FinancialRagService


class _FakeLLMClient:
    is_configured = True

    def __init__(self) -> None:
        self.calls = 0

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        _ = (system_prompt, user_prompt, temperature)
        self.calls += 1
        return {
            "answer": (
                "The HDFC statement states an annual maintenance charge of Rs 590 "
                "applied on 15-Mar-2026 [C1]."
            ),
            "cited_labels": ["C1", "C99"],
            "sufficient_evidence": True,
            "ledger_disclaimer": None,
        }


class _FakeSession:
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None


def _stamp(obj: Any) -> Any:
    now = datetime.now(UTC)
    if getattr(obj, "id", None) is None:
        obj.id = uuid.uuid4()
    if getattr(obj, "created_at", None) is None:
        obj.created_at = now
    obj.updated_at = now
    return obj


class _FakeDocStore:
    def __init__(self) -> None:
        self.docs: dict[uuid.UUID, FinancialDocument] = {}
        self.chunks: dict[uuid.UUID, DocumentChunk] = {}


class _FakeDocRepo:
    def __init__(self, store: _FakeDocStore) -> None:
        self.store = store

    async def add(self, doc: FinancialDocument) -> FinancialDocument:
        _stamp(doc)
        self.store.docs[doc.id] = doc
        return doc

    async def flush(self) -> None:
        return None

    async def refresh(self, instance: Any, *, attribute_names: Any = None) -> Any:
        _ = attribute_names
        return instance

    async def get_by_id_for_user(
        self,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_chunks: bool = True,
    ) -> FinancialDocument | None:
        doc = self.store.docs.get(document_id)
        if doc is None or doc.user_id != user_id:
            return None
        if include_chunks:
            doc.chunks = sorted(
                [c for c in self.store.chunks.values() if c.document_id == doc.id],
                key=lambda c: c.chunk_index,
            )
        return doc

    async def get_by_source_ref(
        self,
        user_id: uuid.UUID,
        source_ref: str,
        *,
        include_chunks: bool = False,
    ) -> FinancialDocument | None:
        for doc in self.store.docs.values():
            if doc.user_id == user_id and doc.source_ref == source_ref:
                if include_chunks:
                    doc.chunks = sorted(
                        [c for c in self.store.chunks.values() if c.document_id == doc.id],
                        key=lambda c: c.chunk_index,
                    )
                return doc
        return None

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
        rows = [
            d
            for d in self.store.docs.values()
            if d.user_id == user_id
            and (document_type is None or d.document_type == document_type)
            and (indexing_status is None or d.indexing_status == indexing_status)
            and (account_id is None or d.account_id == account_id)
        ]
        return rows[offset : offset + limit], len(rows)


class _FakeChunkRepo:
    def __init__(self, store: _FakeDocStore) -> None:
        self.store = store

    async def add(self, chunk: DocumentChunk) -> DocumentChunk:
        _stamp(chunk)
        self.store.chunks[chunk.id] = chunk
        return chunk

    async def flush(self) -> None:
        return None

    async def delete_by_document(self, document_id: uuid.UUID, user_id: uuid.UUID) -> None:
        for cid in [
            c.id
            for c in self.store.chunks.values()
            if c.document_id == document_id and c.user_id == user_id
        ]:
            self.store.chunks.pop(cid, None)

    async def semantic_search(
        self,
        user_id: uuid.UUID,
        *,
        query_embedding: list[float],
        top_k: int = 10,
        min_similarity: float = 0.0,
        document_types: list[FinancialDocumentType] | None = None,
        **kwargs: Any,
    ) -> list[tuple[DocumentChunk, FinancialDocument, float]]:
        _ = min_similarity, kwargs
        hits: list[tuple[DocumentChunk, FinancialDocument, float]] = []
        for chunk in self.store.chunks.values():
            if chunk.user_id != user_id or chunk.embedding is None:
                continue
            doc = self.store.docs[chunk.document_id]
            if document_types and doc.document_type not in document_types:
                continue
            sim = sum(a * b for a, b in zip(query_embedding, chunk.embedding, strict=True))
            hits.append((chunk, doc, float(sim)))
        hits.sort(key=lambda row: row[2], reverse=True)
        return hits[:top_k]

    async def keyword_search(
        self,
        user_id: uuid.UUID,
        *,
        query_text: str,
        top_k: int = 10,
        document_types: list[FinancialDocumentType] | None = None,
        **kwargs: Any,
    ) -> list[tuple[DocumentChunk, FinancialDocument, float]]:
        _ = kwargs
        terms = [t.lower() for t in query_text.split() if len(t) >= 3]
        hits: list[tuple[DocumentChunk, FinancialDocument, float]] = []
        for chunk in self.store.chunks.values():
            if chunk.user_id != user_id:
                continue
            doc = self.store.docs[chunk.document_id]
            if document_types and doc.document_type not in document_types:
                continue
            lowered = chunk.chunk_text.lower()
            matches = sum(1 for t in terms if t in lowered)
            if matches > 0:
                hits.append((chunk, doc, float(matches)))
        hits.sort(key=lambda row: row[2], reverse=True)
        return hits[:top_k]


class _DeterministicEmbedder:
    model = "gemini-embedding-001"
    embedding_version = "v1-4"
    is_configured = True

    def _vec(self, text: str) -> list[float]:
        lower = text.lower()
        return [
            1.0 if "maintenance" in lower or "fee" in lower else 0.1,
            1.0 if "netflix" in lower or "subscription" in lower else 0.1,
            0.2,
            0.2,
        ]

    async def embed_query(self, text: str) -> list[float]:
        return self._vec(text)

    async def embed_documents(
        self,
        texts: list[str],
        *,
        titles: list[str | None] | None = None,
        batch_size: int = 32,
    ) -> list[list[float]]:
        _ = titles, batch_size
        return [self._vec(t) for t in texts]


@pytest.mark.asyncio
async def test_document_intelligence_and_hybrid_search_api_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(id=uuid.uuid4(), email="rag@example.com", full_name="RAG User", is_active=True)
    other_user = User(id=uuid.uuid4(), email="other@example.com", full_name="Other", is_active=True)
    store = _FakeDocStore()
    fake_session: Any = _FakeSession()
    fake_doc_repo: Any = _FakeDocRepo(store)
    fake_chunk_repo: Any = _FakeChunkRepo(store)
    embedder: Any = _DeterministicEmbedder()

    embed_svc = DocumentEmbeddingService(fake_session, embedding_client=embedder)
    embed_svc.doc_repo = fake_doc_repo
    embed_svc.chunk_repo = fake_chunk_repo

    doc_svc = DocumentIntelligenceService(fake_session, embedding_service=embed_svc)
    doc_svc.doc_repo = fake_doc_repo
    doc_svc.chunk_repo = fake_chunk_repo

    retrieval_svc = DocumentRetrievalService(fake_session, embedding_client=embedder)
    retrieval_svc.chunk_repo = fake_chunk_repo

    fake_llm: Any = _FakeLLMClient()
    rag_svc = FinancialRagService(
        fake_session,
        retrieval_service=retrieval_svc,
        llm_client=fake_llm,
    )

    # Add a document owned by another user to verify strict tenant isolation on search.
    other_doc = _stamp(
        FinancialDocument(
            id=uuid.uuid4(),
            user_id=other_user.id,
            document_type=FinancialDocumentType.BANK_NOTICE,
            source_origin="manual_text",
            title="Other User Fee Notice",
            source_ref="other:1",
            content_hash="x" * 64,
            clean_text="Annual maintenance charge Rs 9999 for other user",
            indexing_status=DocumentIndexingStatus.EMBEDDED,
            chunk_count=1,
            doc_metadata={},
        )
    )
    store.docs[other_doc.id] = other_doc
    store.chunks[uuid.uuid4()] = _stamp(
        DocumentChunk(
            id=uuid.uuid4(),
            user_id=other_user.id,
            document_id=other_doc.id,
            chunk_index=0,
            section_type="fee_information",
            page_number=1,
            chunk_text="Annual maintenance charge Rs 9999 for other user",
            token_count=10,
            chunk_hash="y" * 64,
            chunk_metadata={},
            embedding=embedder._vec("maintenance fee"),
        )
    )

    # Stub in-memory PDF extraction for /ingest-pdf test.
    def _fake_extract_pdf(
        pdf_bytes: bytes,
        *,
        password: str | None = None,
    ) -> tuple[str, int]:
        return (
            "[Page 1]\nStatement Summary\nAccount balance Rs 50,000\n\n"
            "Fee Information\nAnnual maintenance charge Rs 590 applied on 15-Mar-2026.",
            1,
        )

    monkeypatch.setattr(
        "app.modules.rag.document_service.extract_pdf_text_in_memory",
        _fake_extract_pdf,
    )

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_document_service] = lambda: doc_svc
    app.dependency_overrides[get_embedding_service] = lambda: embed_svc
    app.dependency_overrides[get_retrieval_service] = lambda: retrieval_svc
    app.dependency_overrides[get_rag_service] = lambda: rag_svc

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # 1. OTP emails are filtered out and NOT embedded
            otp_resp = await client.post(
                "/api/v1/documents/ingest-text",
                json={
                    "title": "HDFC Login OTP",
                    "raw_text": "Your one-time password OTP is 774120. Do not share.",
                    "source_ref": "gmail:otp-1",
                },
            )
            assert otp_resp.status_code == 201
            assert otp_resp.json()["skipped"] is True
            assert otp_resp.json()["skip_reason"] == "otp_or_verification_code"

            # 2. Ingest PDF statement in memory -> masks/chunks/embeds cleanly
            pdf_b64 = base64.b64encode(b"%PDF-1.4 fake pdf bytes").decode("ascii")
            pdf_resp = await client.post(
                "/api/v1/documents/ingest-pdf",
                json={
                    "title": "HDFC Savings Statement March 2026",
                    "file_name": "hdfc-mar.pdf",
                    "content_base64": pdf_b64,
                    "document_type": "bank_statement",
                },
            )
            assert pdf_resp.status_code == 201
            pdf_data = pdf_resp.json()
            assert pdf_data["skipped"] is False
            assert pdf_data["embedded_chunks"] == 2
            doc_id = pdf_data["document"]["id"]
            assert pdf_data["document"]["indexing_status"] == "embedded"

            # 3. Re-calling /embed on unchanged document skips re-embedding
            re_embed = await client.post(f"/api/v1/documents/{doc_id}/embed")
            assert re_embed.status_code == 200
            assert re_embed.json()["skipped_unchanged"] is True
            assert re_embed.json()["embedded_chunks"] == 0

            # 4. Hybrid search finds fee section for user A and excludes user B
            search_resp = await client.post(
                "/api/v1/documents/search",
                json={
                    "query": "annual maintenance charge",
                    "mode": "hybrid",
                    "top_k": 5,
                    "document_types": ["bank_statement"],
                },
            )
            assert search_resp.status_code == 200
            hits = search_resp.json()["results"]
            assert len(hits) >= 1
            assert hits[0]["section_type"] == "fee_information"
            assert hits[0]["document_id"] == doc_id
            assert hits[0]["rerank_score"] is not None
            assert all(h["document_id"] != str(other_doc.id) for h in hits)

            # 5. Batch 3 /query without answer synthesis returns citations + evidence only
            ev_resp = await client.post(
                "/api/v1/documents/query",
                json={
                    "question": "What does the statement say about annual maintenance charge?",
                    "mode": "hybrid",
                    "top_k": 4,
                    "generate_answer": False,
                },
            )
            assert ev_resp.status_code == 200
            ev_data = ev_resp.json()
            assert ev_data["answer"] is None
            assert ev_data["answer_generated"] is False
            assert ev_data["reranked"] is True
            assert len(ev_data["citations"]) >= 1
            assert ev_data["citations"][0]["citation_label"] == "C1"
            assert ev_data["citations"][0]["section_type"] == "fee_information"
            assert ev_data["citations"][0]["page_number"] == 1
            assert fake_llm.calls == 0

            # 6. Batch 3 /query with generate_answer=true synthesizes answer & filters C99
            qa_resp = await client.post(
                "/api/v1/documents/query",
                json={
                    "question": (
                        "How much did I spend total and what annual maintenance charge applies?"
                    ),
                    "mode": "hybrid",
                    "top_k": 4,
                    "generate_answer": True,
                },
            )
            assert qa_resp.status_code == 200
            qa_data = qa_resp.json()
            assert qa_data["answer_generated"] is True
            assert qa_data["sufficient_evidence"] is True
            assert qa_data["used_citation_labels"] == ["C1"]
            assert "Rs 590" in qa_data["answer"]
            assert "Ledger boundary notice" in qa_data["evidence_boundary_note"]
            assert fake_llm.calls == 1

            # 7. Batch 3 /query with no matching chunks returns honest insufficient_evidence=False
            empty_resp = await client.post(
                "/api/v1/documents/query",
                json={
                    "question": "unmatched_unicorn_token_xyz_12345",
                    "mode": "keyword",
                    "generate_answer": True,
                },
            )
            assert empty_resp.status_code == 200
            empty_data = empty_resp.json()
            assert empty_data["answer_generated"] is True
            assert empty_data["sufficient_evidence"] is False
            assert empty_data["citations"] == []
            assert fake_llm.calls == 1
    finally:
        app.dependency_overrides.clear()



@pytest.mark.asyncio
async def test_promote_high_signal_documents_batch_skips_noise() -> None:
    """Verify POST /documents/promote-batch selectively indexes high-signal emails into RAG."""
    from collections.abc import Sequence

    from app.api.dependencies import get_current_user
    from app.api.v1.endpoints.documents import get_document_service
    from app.models.raw_financial_record import (
        EmailClassification,
        RawFinancialRecord,
        RawSourceType,
        RecordProcessingStatus,
    )

    now = datetime.now(UTC)
    user = User(
        id=uuid.uuid4(),
        email="ragbatch@example.com",
        full_name="RAG Batch",
        is_active=True,
    )
    store = _FakeDocStore()
    fake_session: Any = _FakeSession()
    fake_doc_repo: Any = _FakeDocRepo(store)
    fake_chunk_repo: Any = _FakeChunkRepo(store)
    embedder: Any = _DeterministicEmbedder()

    rec_statement = RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="stmt-email-1",
        sender="statements@hdfcbank.net",
        sender_email="statements@hdfcbank.net",
        subject="Your Monthly Credit Card Fee Notice",
        received_at=now,
        raw_content=(
            "Dear Customer, Annual Maintenance Charge Rs 500 + GST applies on your card "
            "and late payment fee rules are updated in the statement summary."
        ),
        content_hash="r1" * 32,
        classification=EmailClassification.STATEMENT,
        processing_status=RecordProcessingStatus.EXTRACTED,
        created_at=now,
        updated_at=now,
    )
    rec_otp = RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=user.id,
        source_type=RawSourceType.GMAIL,
        source_record_id="otp-email-1",
        sender="noreply@bank.example",
        sender_email="noreply@bank.example",
        subject="Your OTP verification code",
        received_at=now,
        raw_content="Your one-time password OTP is 445566 to login.",
        content_hash="r2" * 32,
        classification=EmailClassification.OTHER,
        processing_status=RecordProcessingStatus.CLASSIFIED,
        created_at=now,
        updated_at=now,
    )

    class _FakeRawRepoForRag:
        def __init__(self, records: list[RawFinancialRecord]) -> None:
            self.by_id = {r.id: r for r in records}

        async def get_by_id_for_user(
            self,
            record_id: uuid.UUID,
            user_id: uuid.UUID,
            *,
            include_attachments: bool = True,
        ) -> RawFinancialRecord | None:
            _ = include_attachments
            rec = self.by_id.get(record_id)
            return rec if rec and rec.user_id == user_id else None

        async def list_for_rag_promotion(
            self,
            user_id: uuid.UUID,
            *,
            classifications: Sequence[EmailClassification],
            limit: int = 100,
        ) -> list[RawFinancialRecord]:
            wanted = set(classifications)
            rows = [
                r
                for r in self.by_id.values()
                if r.user_id == user_id and r.classification in wanted
            ]
            return rows[:limit]

    embed_svc = DocumentEmbeddingService(fake_session, embedding_client=embedder)
    embed_svc.doc_repo = fake_doc_repo
    embed_svc.chunk_repo = fake_chunk_repo

    doc_svc = DocumentIntelligenceService(fake_session, embedding_service=embed_svc)
    doc_svc.doc_repo = fake_doc_repo
    doc_svc.chunk_repo = fake_chunk_repo
    doc_svc.raw_record_repo = _FakeRawRepoForRag([rec_statement, rec_otp])  # type: ignore[assignment]

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_document_service] = lambda: doc_svc

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/documents/promote-batch",
                json={"limit": 50, "auto_index": True},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["scanned"] == 2
            assert data["promoted"] == 1
            assert data["skipped_noise"] == 1
            assert data["embedded_chunks"] >= 1
            assert len(data["documents"]) == 1
            assert data["documents"][0]["title"] == "Your Monthly Credit Card Fee Notice"
    finally:
        app.dependency_overrides.clear()
