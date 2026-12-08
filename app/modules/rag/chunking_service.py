"""Document-aware section chunking for statements, receipts, and financial emails."""

import hashlib
import math
import re
from dataclasses import dataclass, field
from typing import Any

from app.models.financial_document import FinancialDocumentType

_PAGE_MARKER_RE = re.compile(r"^\s*\[Page\s+(\d+)\]\s*$", re.IGNORECASE)

_SECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "statement_overview",
        re.compile(
            r"^\s*(?:statement\s+summary|account\s+summary|summary\s+of\s+account|"
            r"billing\s+summary|payment\s+summary)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "account_info",
        re.compile(
            r"^\s*(?:account\s+(?:details|information|holder)|customer\s+details|"
            r"card\s+details|primary\s+cardholder)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "fee_information",
        re.compile(
            r"^\s*(?:fee\s+(?:information|details|summary)|"
            r"fees?\s*(?:&|and)?\s*charges|interest\s+charges|finance\s+charges|"
            r"schedule\s+of\s+charges|annual\s+fee|late\s+payment\s+fee)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "transaction_section",
        re.compile(
            r"^\s*(?:transactions?|transaction\s+(?:details|history|summary)|"
            r"account\s+activity|domestic\s+transactions|international\s+transactions)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "terms_and_conditions",
        re.compile(
            r"^\s*(?:terms\s*(?:&|and)\s*conditions|important\s+information|"
            r"disclosures?|notes\s+to\s+statement)\b",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class ChunkDraft:
    """Section-aware chunk candidate prior to embedding and DB persistence."""

    chunk_index: int
    section_type: str
    page_number: int | None
    chunk_text: str
    token_count: int
    chunk_hash: str
    metadata: dict[str, Any] = field(default_factory=dict)


def estimate_token_count(text: str) -> int:
    """Approximate token count cleanly without heavy tokenizer dependencies."""
    stripped = text.strip()
    if not stripped:
        return 0
    return max(1, math.ceil(len(stripped) / 4))


def _default_section_for_doc(doc_type: FinancialDocumentType) -> str:
    """Choose a sensible initial section label by document type."""
    if doc_type in (
        FinancialDocumentType.BANK_STATEMENT,
        FinancialDocumentType.CREDIT_CARD_STATEMENT,
    ):
        return "statement_overview"
    if doc_type in (FinancialDocumentType.INVOICE, FinancialDocumentType.RECEIPT):
        return "receipt_details"
    if doc_type == FinancialDocumentType.FEE_EXPLANATION:
        return "fee_information"
    if doc_type in (
        FinancialDocumentType.FINANCIAL_EMAIL,
        FinancialDocumentType.SUBSCRIPTION_NOTICE,
        FinancialDocumentType.BANK_NOTICE,
    ):
        return "email_body"
    return "general"


def _detect_section_heading(line: str) -> str | None:
    """Detect semantic statement/document section headings on a line."""
    for section_name, pattern in _SECTION_PATTERNS:
        if pattern.search(line):
            return section_name
    lowered = line.lower()
    if (
        len(line.strip()) <= 80
        and any(tok in lowered for tok in ("late fee", "annual fee", "interest rate", "apr"))
    ):
        return "fee_information"
    return None


@dataclass(slots=True)
class _SectionBlock:
    section_type: str
    page_number: int | None
    lines: list[str]


def _split_oversized_text(
    text: str,
    *,
    max_tokens: int,
    overlap_tokens: int,
) -> list[str]:
    """Split an oversized section block along line/paragraph boundaries with overlap."""
    if estimate_token_count(text) <= max_tokens:
        return [text]

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    units: list[str] = []
    for para in paragraphs:
        if estimate_token_count(para) <= max_tokens:
            units.append(para)
        else:
            for line in para.splitlines():
                stripped = line.strip()
                if stripped:
                    units.append(stripped)

    pieces: list[str] = []
    current: list[str] = []
    current_tokens = 0

    for unit in units:
        unit_tokens = estimate_token_count(unit)
        if current and current_tokens + unit_tokens > max_tokens:
            pieces.append("\n".join(current))
            # Retain trailing context up to overlap_tokens.
            overlap_buf: list[str] = []
            overlap_sum = 0
            for prev in reversed(current):
                prev_tok = estimate_token_count(prev)
                if overlap_sum + prev_tok > overlap_tokens:
                    break
                overlap_buf.insert(0, prev)
                overlap_sum += prev_tok
            current = [*overlap_buf, unit]
            current_tokens = overlap_sum + unit_tokens
        else:
            current.append(unit)
            current_tokens += unit_tokens

    if current:
        pieces.append("\n".join(current))
    return pieces


def chunk_document_text(
    clean_text: str,
    *,
    document_type: FinancialDocumentType,
    max_tokens: int = 380,
    overlap_tokens: int = 40,
) -> list[ChunkDraft]:
    """Split cleaned financial document text into semantic section-aware chunks."""
    if not clean_text.strip():
        return []

    default_section = _default_section_for_doc(document_type)
    blocks: list[_SectionBlock] = []
    current_section = default_section
    current_page: int | None = 1 if _PAGE_MARKER_RE.search(clean_text.splitlines()[0]) else None
    current_lines: list[str] = []

    for raw_line in clean_text.splitlines():
        page_match = _PAGE_MARKER_RE.match(raw_line)
        if page_match:
            if current_lines:
                blocks.append(
                    _SectionBlock(
                        section_type=current_section,
                        page_number=current_page,
                        lines=current_lines,
                    )
                )
                current_lines = []
            current_page = int(page_match.group(1))
            continue

        heading_section = _detect_section_heading(raw_line)
        if heading_section is not None and heading_section != current_section and current_lines:
            blocks.append(
                _SectionBlock(
                    section_type=current_section,
                    page_number=current_page,
                    lines=current_lines,
                )
            )
            current_section = heading_section
            current_lines = [raw_line]
            continue

        if heading_section is not None:
            current_section = heading_section
        current_lines.append(raw_line)

    if current_lines:
        blocks.append(
            _SectionBlock(
                section_type=current_section,
                page_number=current_page,
                lines=current_lines,
            )
        )

    drafts: list[ChunkDraft] = []
    next_index = 0
    for block in blocks:
        block_text = "\n".join(block.lines).strip()
        if not block_text:
            continue
        for piece in _split_oversized_text(
            block_text,
            max_tokens=max_tokens,
            overlap_tokens=overlap_tokens,
        ):
            cleaned_piece = piece.strip()
            if not cleaned_piece:
                continue
            drafts.append(
                ChunkDraft(
                    chunk_index=next_index,
                    section_type=block.section_type,
                    page_number=block.page_number,
                    chunk_text=cleaned_piece,
                    token_count=estimate_token_count(cleaned_piece),
                    chunk_hash=hashlib.sha256(cleaned_piece.encode("utf-8")).hexdigest(),
                    metadata={
                        "section_type": block.section_type,
                        "page_number": block.page_number,
                    },
                )
            )
            next_index += 1

    return drafts
