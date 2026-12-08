"""Deterministic financial-domain reranking for hybrid retrieved document chunks."""

import math
import re
from datetime import UTC, datetime

from app.modules.rag.schemas import RetrievedChunk

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "the",
        "to",
        "was",
        "what",
        "when",
        "where",
        "which",
        "why",
        "with",
    }
)

_SECTION_INTENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "fee_information": (
        "fee",
        "fees",
        "charge",
        "charges",
        "annual",
        "maintenance",
        "late",
        "penalty",
        "interest",
        "apr",
        "gst",
        "forex",
        "markup",
        "surcharge",
        "waiver",
    ),
    "terms_and_conditions": (
        "term",
        "terms",
        "condition",
        "conditions",
        "policy",
        "clause",
        "notice",
        "effective",
        "revision",
        "disclosure",
        "rule",
    ),
    "statement_overview": (
        "summary",
        "statement",
        "opening",
        "closing",
        "minimum",
        "due",
        "total",
        "credit limit",
        "available",
    ),
    "account_info": (
        "account",
        "holder",
        "ifsc",
        "branch",
        "cardholder",
        "customer",
        "number",
    ),
    "transaction_section": (
        "transaction",
        "transactions",
        "purchase",
        "debit",
        "credit",
        "merchant",
        "paid",
        "refund",
    ),
    "receipt_details": (
        "receipt",
        "invoice",
        "order",
        "tax",
        "gstin",
        "item",
        "subtotal",
    ),
}

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")


def _extract_meaningful_tokens(text: str) -> list[str]:
    return [
        tok
        for tok in _TOKEN_RE.findall(text.lower())
        if tok not in _STOPWORDS and len(tok) > 1
    ]


def _lexical_overlap_score(query: str, chunk: RetrievedChunk) -> float:
    """Score exact query-term coverage and phrase hits in chunk text and document title."""
    tokens = _extract_meaningful_tokens(query)
    if not tokens:
        return 0.0

    haystack = f"{chunk.document_title}\n{chunk.chunk_text}".lower()
    unique_tokens = set(tokens)
    matched = sum(1 for tok in unique_tokens if tok in haystack)
    coverage = matched / len(unique_tokens)

    # Reward multi-word consecutive phrase hits (e.g. "annual maintenance charge").
    phrase_bonus = 0.0
    if len(tokens) >= 2:
        bigrams = [f"{tokens[i]} {tokens[i + 1]}" for i in range(len(tokens) - 1)]
        bigram_hits = sum(1 for bg in bigrams if bg in haystack)
        phrase_bonus = 0.25 * (bigram_hits / len(bigrams))

    # Reward numeric reference/amount matches (invoice IDs, fee figures, years).
    numeric_tokens = [tok for tok in unique_tokens if any(ch.isdigit() for ch in tok)]
    numeric_bonus = 0.0
    if numeric_tokens:
        num_hits = sum(1 for num in numeric_tokens if num in haystack)
        numeric_bonus = 0.2 * (num_hits / len(numeric_tokens))

    return min(1.0, coverage * 0.7 + phrase_bonus + numeric_bonus)


def _section_affinity_score(query_tokens: set[str], section_type: str) -> float:
    """Reward chunks whose section type directly aligns with the user's financial intent."""
    keywords = _SECTION_INTENT_KEYWORDS.get(section_type)
    if not keywords or not query_tokens:
        return 0.0
    hits = sum(1 for kw in keywords if kw in query_tokens)
    if hits == 0:
        return 0.0
    return min(1.0, 0.55 + 0.15 * (hits - 1))


def _recency_score(document_date: datetime | None, *, now: datetime) -> float:
    """Apply a gentle recency prior decaying smoothly over ~2 years."""
    if document_date is None:
        return 0.3
    dt = document_date if document_date.tzinfo is not None else document_date.replace(tzinfo=UTC)
    age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
    return math.exp(-age_days / 365.0)


def _sort_key_rerank(item: RetrievedChunk) -> tuple[float, float]:
    """Deterministic sort key favoring rerank_score then hybrid_score."""
    return (item.rerank_score or 0.0, item.hybrid_score)


class RerankService:
    """Domain-tuned financial reranker combining RRF score, lexical precision, and section fit."""

    def rerank(
        self,
        *,
        query: str,
        chunks: list[RetrievedChunk],
        top_k: int,
        now: datetime | None = None,
    ) -> list[RetrievedChunk]:
        """Score and sort candidate chunks by combined retrieval and domain relevance."""
        if not chunks:
            return []

        reference_now = now or datetime.now(UTC)
        max_hybrid = max((c.hybrid_score for c in chunks), default=0.0)
        query_tokens = set(_extract_meaningful_tokens(query))

        reranked: list[RetrievedChunk] = []
        for chunk in chunks:
            norm_hybrid = (chunk.hybrid_score / max_hybrid) if max_hybrid > 0 else 0.0
            lexical = _lexical_overlap_score(query, chunk)
            section_fit = _section_affinity_score(query_tokens, chunk.section_type)
            recency = _recency_score(chunk.document_date, now=reference_now)

            combined_score = (
                0.50 * norm_hybrid
                + 0.25 * lexical
                + 0.17 * section_fit
                + 0.08 * recency
            )
            reranked.append(
                chunk.model_copy(update={"rerank_score": round(combined_score, 6)})
            )

        reranked.sort(key=_sort_key_rerank, reverse=True)
        return reranked[:top_k]
