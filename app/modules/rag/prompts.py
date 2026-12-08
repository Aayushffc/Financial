"""Prompt templates for strictly grounded financial document Q&A with citations."""

from collections.abc import Sequence

from app.modules.rag.schemas import RetrievedChunk

RAG_GROUNDED_QA_SYSTEM_PROMPT = """You are FinSight AI's document evidence assistant.

STRICT RULES:
1. Answer ONLY using facts explicitly stated in the provided Retrieved Document Excerpts.
2. NEVER invent figures, dates, fees, terms, or merchant names not present in the excerpts.
3. Cite supporting excerpts inline using their bracketed label (for example [C1], [C2]).
4. RAG IS EVIDENCE, NOT THE FINANCIAL LEDGER:
   - You may explain fees, terms, notice details, billing policies, statement summaries,
     and receipts stated in the documents.
   - If the user asks for authoritative spending totals, category sums, net cashflow,
     or current account balances across transactions, state clearly that retrieved document
     excerpts do not compute authoritative ledger totals and structured ledger queries are required.
5. If the excerpts do not contain enough information to answer reliably, set
   "sufficient_evidence" to false and explain exactly what is missing.

Return ONLY a valid JSON object with this schema:
{
  "answer": "Concise, accurate answer grounded in excerpts with inline [C#] citations.",
  "cited_labels": ["C1"],
  "sufficient_evidence": true,
  "ledger_disclaimer": null
}
"""


def format_evidence_context(chunks: Sequence[RetrievedChunk]) -> str:
    """Format retrieved chunks into labeled documentary evidence blocks for LLM grounding."""
    blocks: list[str] = []
    for idx, chunk in enumerate(chunks, start=1):
        label = f"C{idx}"
        page_label = f"page {chunk.page_number}" if chunk.page_number is not None else "page n/a"
        date_label = (
            chunk.document_date.date().isoformat()
            if chunk.document_date is not None
            else "date n/a"
        )
        blocks.append(
            f"[{label}] title={chunk.document_title!r} | type={chunk.document_type.value} | "
            f"section={chunk.section_type} | {page_label} | {date_label}\n"
            f"{chunk.chunk_text.strip()}"
        )
    return "\n\n---\n\n".join(blocks)


def build_rag_qa_prompts(
    *,
    question: str,
    chunks: Sequence[RetrievedChunk],
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for citation-backed document Q&A."""
    context = format_evidence_context(chunks)
    user_prompt = (
        f"User Question:\n{question.strip()}\n\n"
        f"Retrieved Document Excerpts:\n{context}\n\n"
        "Respond with JSON only."
    )
    return RAG_GROUNDED_QA_SYSTEM_PROMPT, user_prompt
