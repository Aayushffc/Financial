"""Batch 3 RAG Service: hybrid retrieval, reranking, citations, and grounded Q&A."""

import re

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ai_security import (
    ai_rate_limiter,
    assert_safe_ai_input,
    redact_sensitive_financial_text,
)
from app.core.exceptions import ExternalServiceError
from app.infra.llm.client import GroqLLMClient
from app.models.user import User
from app.modules.rag.prompts import build_rag_qa_prompts
from app.modules.rag.retrieval_service import DocumentRetrievalService
from app.modules.rag.schemas import (
    DocumentCitation,
    DocumentQueryRequest,
    DocumentQueryResponse,
    DocumentSearchRequest,
    RetrievedChunk,
)

_DEFAULT_LEDGER_BOUNDARY_NOTE = (
    "Document RAG returns documentary evidence and citations from statements, receipts, and "
    "notices; use structured ledger queries for authoritative transaction totals or balances."
)

_LEDGER_AGGREGATE_RE = re.compile(
    r"\b(?:how\s+much\s+did\s+i\s+spend|total\s+spend(?:ing)?|monthly\s+spend(?:ing)?|"
    r"sum\s+of\s+transactions|net\s+cash\s*flow|current\s+account\s+balance)\b",
    re.IGNORECASE,
)


def _build_excerpt(text: str, *, max_chars: int = 280) -> str:
    """Collapse excessive whitespace and truncate cleanly at word boundaries."""
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= max_chars:
        return compact
    clipped = compact[: max_chars - 3].rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"{clipped}..." if clipped else f"{compact[: max_chars - 3]}..."


def build_citations(chunks: list[RetrievedChunk]) -> list[DocumentCitation]:
    """Build deterministic C1..Cn provenance citations for retrieved document chunks."""
    citations: list[DocumentCitation] = []
    for idx, chunk in enumerate(chunks, start=1):
        score = chunk.rerank_score if chunk.rerank_score is not None else chunk.hybrid_score
        citations.append(
            DocumentCitation(
                citation_label=f"C{idx}",
                document_id=chunk.document_id,
                document_title=chunk.document_title,
                document_type=chunk.document_type,
                source_origin=chunk.source_origin,
                document_date=chunk.document_date,
                chunk_id=chunk.chunk_id,
                chunk_index=chunk.chunk_index,
                section_type=chunk.section_type,
                page_number=chunk.page_number,
                excerpt=_build_excerpt(chunk.chunk_text),
                relevance_score=round(score, 6),
            )
        )
    return citations


class FinancialRagService:
    """High-level RAG orchestrator delivering evidence, citations, and grounded Q&A."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        retrieval_service: DocumentRetrievalService | None = None,
        llm_client: GroqLLMClient | None = None,
    ) -> None:
        """Initialize RAG service with retrieval pipeline and optional Groq LLM client."""
        self.session = session
        self.retrieval_service = retrieval_service or DocumentRetrievalService(session)
        self.llm_client = llm_client or GroqLLMClient()

    async def query_documents(
        self,
        user: User,
        payload: DocumentQueryRequest,
    ) -> DocumentQueryResponse:
        """Retrieve relevant evidence chunks with citations and optionally synthesize an answer."""
        ai_rate_limiter.check_and_consume(user_id=user.id, scope="rag_query")
        assert_safe_ai_input(payload.question, context="rag_query")
        search_res = await self.retrieval_service.search_documents(
            user,
            DocumentSearchRequest(
                query=payload.question,
                mode=payload.mode,
                top_k=payload.top_k,
                min_similarity=payload.min_similarity,
                rerank=payload.rerank,
                document_ids=payload.document_ids,
                document_types=payload.document_types,
                section_types=payload.section_types,
                account_id=payload.account_id,
                start_at=payload.start_at,
                end_at=payload.end_at,
            ),
        )
        evidence = search_res.results
        citations = build_citations(evidence)
        boundary_note = _DEFAULT_LEDGER_BOUNDARY_NOTE
        if _LEDGER_AGGREGATE_RE.search(payload.question):
            boundary_note = (
                "Ledger boundary notice: document search provides statement/receipt excerpts "
                "only and must not be used to compute authoritative monthly or category totals. "
                + _DEFAULT_LEDGER_BOUNDARY_NOTE
            )

        if not payload.generate_answer:
            return DocumentQueryResponse(
                question=payload.question,
                mode=payload.mode,
                reranked=payload.rerank,
                evidence=evidence,
                citations=citations,
                answer=None,
                answer_generated=False,
                sufficient_evidence=bool(evidence),
                used_citation_labels=[],
                evidence_boundary_note=boundary_note,
            )

        if not evidence:
            return DocumentQueryResponse(
                question=payload.question,
                mode=payload.mode,
                reranked=payload.rerank,
                evidence=[],
                citations=[],
                answer=(
                    "No matching excerpts were found in your processed financial documents "
                    "to answer this question."
                ),
                answer_generated=True,
                sufficient_evidence=False,
                used_citation_labels=[],
                evidence_boundary_note=boundary_note,
            )

        if not self.llm_client.is_configured:
            raise ExternalServiceError(
                "Groq API key is required when generate_answer=true."
            )

        system_prompt, user_prompt = build_rag_qa_prompts(
            question=payload.question,
            chunks=evidence,
        )
        parsed = await self.llm_client.complete_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.0,
        )

        raw_answer = parsed.get("answer")
        answer = (
            redact_sensitive_financial_text(raw_answer.strip())
            if isinstance(raw_answer, str) and raw_answer.strip()
            else "Retrieved document excerpts were reviewed, but no grounded answer was returned."
        )

        valid_labels = {citation.citation_label for citation in citations}
        raw_cited = parsed.get("cited_labels")
        used_labels: list[str] = []
        if isinstance(raw_cited, list):
            for item in raw_cited:
                if isinstance(item, str):
                    normalized = item.strip().upper()
                    if normalized in valid_labels and normalized not in used_labels:
                        used_labels.append(normalized)

        # Fallback: extract any valid inline [C#] tags present in the answer itself.
        if not used_labels:
            for match in re.findall(r"\[(C\d+)\]", answer.upper()):
                if match in valid_labels and match not in used_labels:
                    used_labels.append(match)

        sufficient_raw = parsed.get("sufficient_evidence")
        sufficient = (
            sufficient_raw
            if isinstance(sufficient_raw, bool)
            else bool(used_labels)
        )

        ledger_disclaimer = parsed.get("ledger_disclaimer")
        if isinstance(ledger_disclaimer, str) and ledger_disclaimer.strip():
            boundary_note = f"{ledger_disclaimer.strip()} | {boundary_note}"

        return DocumentQueryResponse(
            question=payload.question,
            mode=payload.mode,
            reranked=payload.rerank,
            evidence=evidence,
            citations=citations,
            answer=answer,
            answer_generated=True,
            sufficient_evidence=sufficient,
            used_citation_labels=used_labels,
            evidence_boundary_note=boundary_note,
        )
