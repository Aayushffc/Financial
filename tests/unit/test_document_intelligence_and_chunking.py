"""Unit tests for Phase 5 Batches 1-2 document intelligence, chunking, and embeddings."""

import io
import json
import math
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from pypdf import PdfWriter

from app.infra.llm.embeddings import GeminiEmbeddingClient
from app.models.financial_document import (
    DocumentChunk,
    DocumentSourceOrigin,
    FinancialDocument,
    FinancialDocumentType,
)
from app.modules.rag.chunking_service import chunk_document_text
from app.modules.rag.document_service import (
    classify_document_type,
    extract_pdf_text_in_memory,
    is_otp_or_noise_text,
    sanitize_document_text,
)
from app.modules.rag.prompts import build_rag_qa_prompts
from app.modules.rag.reranking_service import RerankService
from app.modules.rag.retrieval_service import fuse_hybrid_results
from app.modules.rag.schemas import RetrievedChunk


def _sample_pdf_bytes() -> bytes:
    """Create a tiny valid blank-page PDF in memory (metadata/text tested separately)."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class TestDocumentIntelligenceHelpers:
    """Validate OTP filtering, PAN redaction, doc classification, and section chunking."""

    def test_otp_filter_skips_otp_only_but_preserves_fee_notice(self) -> None:
        assert (
            is_otp_or_noise_text("Login OTP", "Your OTP is 482910 valid for 5 minutes.")
            == "otp_or_verification_code"
        )
        assert (
            is_otp_or_noise_text(
                "Promo",
                "Check out our festival deals!",
                classification="ignored",
            )
            == "ignored_email_classification"
        )
        assert (
            is_otp_or_noise_text(
                "Annual Maintenance Charge Statement",
                "Account Statement: An annual maintenance charge of Rs. 590 applies.",
            )
            is None
        )

    def test_sanitize_masks_pan_and_cvv_while_preserving_amounts(self) -> None:
        raw = "Card 4111 2222 3333 4444 CVV: 892 charged Rs. 1,499.00 on 10-Mar-2026"
        sanitized = sanitize_document_text(raw)
        assert "4111" not in sanitized
        assert "XXXX-XXXX-XXXX-4444" in sanitized
        assert "892" not in sanitized
        assert "Rs. 1,499.00" in sanitized

    def test_classify_document_type_and_section_chunking(self) -> None:
        doc_type = classify_document_type(
            title="HDFC Credit Card Statement March 2026",
            text="Minimum amount due Rs 2,500",
        )
        assert doc_type == FinancialDocumentType.CREDIT_CARD_STATEMENT

        text = (
            "[Page 1]\n"
            "Statement Summary\n"
            "Opening Balance: Rs 12,000.00\n"
            "Closing Balance: Rs 18,450.00\n\n"
            "Fee Information\n"
            "Annual Maintenance Charge: Rs 500 + GST\n"
            "Late payment fee applies after due date.\n\n"
            "[Page 2]\n"
            "Transaction Details\n"
            "05-Mar-2026 Swiggy Rs 450.00\n"
        )
        chunks = chunk_document_text(text, document_type=doc_type, max_tokens=200)
        assert [c.section_type for c in chunks] == [
            "statement_overview",
            "fee_information",
            "transaction_section",
        ]
        assert [c.page_number for c in chunks] == [1, 1, 2]
        assert all(c.token_count > 0 for c in chunks)

    def test_extract_pdf_text_rejects_empty_text_pdf_without_saving(self) -> None:
        blank_pdf = _sample_pdf_bytes()
        with pytest.raises(Exception, match="No extractable text"):
            extract_pdf_text_in_memory(blank_pdf)


@pytest.mark.asyncio
async def test_gemini_embedding_client_retries_429_and_normalizes_vectors() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if request.url.path.endswith(":embedContent") and attempts["count"] == 1:
            return httpx.Response(429, text="rate limit")
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith(":embedContent"):
            assert body["taskType"] == "RETRIEVAL_QUERY"
            assert body["outputDimensionality"] == 4
            return httpx.Response(200, json={"embedding": {"values": [3.0, 4.0, 0.0, 0.0]}})
        reqs = body["requests"]
        return httpx.Response(
            200,
            json={"embeddings": [{"values": [1.0, 1.0, 0.0, 0.0]} for _ in reqs]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = GeminiEmbeddingClient(
            api_key="test-gemini-key",
            dimensions=4,
            http_client=http_client,
            max_retries=1,
        )
        q_vec = await client.embed_query("annual maintenance fee")
        assert math.isclose(q_vec[0], 0.6, rel_tol=1e-5)
        assert math.isclose(q_vec[1], 0.8, rel_tol=1e-5)

        doc_vecs = await client.embed_documents(["chunk a", "chunk b", "chunk c"], batch_size=2)
        assert len(doc_vecs) == 3
        assert math.isclose(math.sqrt(sum(v * v for v in doc_vecs[0])), 1.0, rel_tol=1e-5)


def test_fuse_hybrid_results_prefers_chunks_matching_both_vector_and_keyword() -> None:
    user_id = uuid.uuid4()
    doc = FinancialDocument(
        id=uuid.uuid4(),
        user_id=user_id,
        document_type=FinancialDocumentType.BANK_STATEMENT,
        source_origin=DocumentSourceOrigin.STATEMENT_PDF,
        title="HDFC March Statement",
        document_date=datetime(2026, 3, 31, tzinfo=UTC),
        source_ref="stmt:1",
        content_hash="a" * 64,
        clean_text="...",
    )
    chunk_both = DocumentChunk(
        id=uuid.uuid4(),
        user_id=user_id,
        document_id=doc.id,
        chunk_index=0,
        section_type="fee_information",
        page_number=1,
        chunk_text="Annual maintenance charge Rs 590",
        token_count=8,
        chunk_hash="b" * 64,
        chunk_metadata={},
    )
    chunk_vec_only = DocumentChunk(
        id=uuid.uuid4(),
        user_id=user_id,
        document_id=doc.id,
        chunk_index=1,
        section_type="terms_and_conditions",
        page_number=2,
        chunk_text="General account terms",
        token_count=5,
        chunk_hash="c" * 64,
        chunk_metadata={},
    )

    fused = fuse_hybrid_results(
        semantic_hits=[(chunk_vec_only, doc, 0.91), (chunk_both, doc, 0.89)],
        keyword_hits=[(chunk_both, doc, 0.42)],
        top_k=5,
    )
    assert fused[0].chunk_id == chunk_both.id
    assert fused[0].semantic_score == 0.89
    assert fused[0].keyword_score == 0.42


def test_rerank_service_promotes_fee_section_with_exact_lexical_and_intent_match() -> None:
    doc_id = uuid.uuid4()
    now = datetime(2026, 4, 1, tzinfo=UTC)
    candidate_terms = RetrievedChunk(
        chunk_id=uuid.uuid4(),
        document_id=doc_id,
        document_title="HDFC Credit Card Terms",
        document_type=FinancialDocumentType.CREDIT_CARD_STATEMENT,
        source_origin=DocumentSourceOrigin.STATEMENT_PDF,
        document_date=datetime(2026, 3, 25, tzinfo=UTC),
        chunk_index=0,
        section_type="terms_and_conditions",
        page_number=4,
        chunk_text="Cardholders must keep contact details current under card terms.",
        token_count=10,
        semantic_score=0.78,
        keyword_score=None,
        hybrid_score=0.0110,
    )
    candidate_fee = RetrievedChunk(
        chunk_id=uuid.uuid4(),
        document_id=doc_id,
        document_title="HDFC Credit Card Statement",
        document_type=FinancialDocumentType.CREDIT_CARD_STATEMENT,
        source_origin=DocumentSourceOrigin.STATEMENT_PDF,
        document_date=datetime(2026, 3, 30, tzinfo=UTC),
        chunk_index=1,
        section_type="fee_information",
        page_number=2,
        chunk_text="Late payment fee of Rs 750 and annual fee Rs 500 apply after due date.",
        token_count=15,
        semantic_score=0.76,
        keyword_score=0.61,
        hybrid_score=0.0108,
    )

    reranked = RerankService().rerank(
        query="What is the late payment fee charge?",
        chunks=[candidate_terms, candidate_fee],
        top_k=2,
        now=now,
    )
    assert reranked[0].chunk_id == candidate_fee.chunk_id
    assert reranked[0].rerank_score is not None
    assert reranked[1].rerank_score is not None
    assert reranked[0].rerank_score > reranked[1].rerank_score


def test_rag_prompts_format_provenance_and_ledger_boundary() -> None:
    chunk = RetrievedChunk(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_title="HDFC March Statement",
        document_type=FinancialDocumentType.BANK_STATEMENT,
        source_origin=DocumentSourceOrigin.STATEMENT_PDF,
        document_date=datetime(2026, 3, 31, tzinfo=UTC),
        chunk_index=0,
        section_type="fee_information",
        page_number=2,
        chunk_text="Annual maintenance charge Rs 590 debited.",
        token_count=8,
        hybrid_score=0.02,
    )
    sys_prompt, user_prompt = build_rag_qa_prompts(
        question="What annual fee is listed?",
        chunks=[chunk],
    )
    assert "RAG IS EVIDENCE, NOT THE FINANCIAL LEDGER" in sys_prompt
    assert "[C1] title='HDFC March Statement'" in user_prompt
    assert "section=fee_information | page 2 | 2026-03-31" in user_prompt
