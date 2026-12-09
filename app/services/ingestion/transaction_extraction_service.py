"""Transaction information extraction from classified financial records."""

import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.llm import GroqLLMClient
from app.models.raw_financial_record import (
    EmailClassification,
    RawFinancialRecord,
    RecordProcessingStatus,
)
from app.repositories import RawFinancialRecordRepository

AmountType = Literal["deterministic", "llm_groq", "hybrid"]

_PRIMARY_AMOUNT_PATTERNS = (
    re.compile(
        r"(?:spent|debited|credited|paid|charged|received|withdrawn|deposited|transfer(?:red)?)"
        r"[^.\n]{0,40}?(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)"
        r"[^.\n]{0,40}?(?:spent|debited|credited|paid|charged|received|withdrawn|deposited)",
        re.IGNORECASE,
    ),
    re.compile(r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE),
)

_AVL_BAL_RE = re.compile(
    r"(?:avl\.?\s*bal(?:ance)?|available\s+bal(?:ance)?|closing\s+balance)"
    r"[:\s-]*(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_TOTAL_DUE_RE = re.compile(
    r"(?:total\s+(?:amount\s+)?due)[:\s-]*(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_MIN_DUE_RE = re.compile(
    r"(?:minimum\s+(?:amount\s+)?due)[:\s-]*(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_DUE_DATE_RE = re.compile(
    r"(?:due\s+(?:date|on|by)|pay\s+by)[:\s-]*"
    r"(\d{1,2}[-/ ]\w{3,9}[-/ ]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",
    re.IGNORECASE,
)
_ACCOUNT_HINT_RE = re.compile(
    r"(?:a/c|acct|account|card)\s*(?:no\.?|number|ending(?:\s+with)?|xx+|\*+)?\s*[*xX-]*(\d{4})\b",
    re.IGNORECASE,
)
_MASKED_DIGITS_RE = re.compile(r"(?:^|(?<=[\s:(/\-.]))(?:xx+|\*{2,})-?(\d{4})\b", re.IGNORECASE)
_REF_RE = re.compile(
    r"(?:upi\s*ref(?:\s*no\.?)?|utr|rrn|ref(?:erence)?\s*(?:no\.?|id)?|txn\s*id)"
    r"[:\s#-]*([A-Za-z0-9]{6,32})",
    re.IGNORECASE,
)
_MERCHANT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:merchant(?:\s+name)?|payee|beneficiary|info)\s*[:\-]\s*"
        r"([A-Za-z0-9&._@/' -]{2,60}?)"
        r"(?=\s+(?:on|via|using|from|for|ref|upi|avl|if|not|$)|[.,;\n]|$)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:spent|debited|paid|charged)\s+(?:rs\.?|inr|₹)?[\d,.\s]*(?:on|via|using|from)?[^.\n]{0,55}?"
        r"\b(?:at|towards|to)\s+([A-Za-z0-9&._@/' -]{2,60}?)"
        r"(?=\s+(?:on|via|using|from|for|ref|upi|avl|if|not|$)|[.,;\n]|$)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:paid\s+to|transferred\s+to|sent\s+to)\s+([A-Za-z0-9&._@/' -]{2,60}?)"
        r"(?=\s+(?:on|via|using|from|for|ref|upi|avl|if|not|$)|[.,;\n]|$)",
        re.IGNORECASE,
    ),
    re.compile(r"\b([a-zA-Z0-9._-]{2,40}@[a-zA-Z]{3,20})\b"),
)
_BOILERPLATE_MERCHANT_RE = re.compile(
    r"\b(?:help you|inform you|read secure|secure banking|preferred language|"
    r"more opportunities|service to you|protect your|credit score|view details|"
    r"check your|transaction details|your account|click here|know more|"
    r"report fraud|dear customer|customer|unsubscribe|under|"
    r"is credited|debited by|card no|account no)\b",
    re.IGNORECASE,
)


def _is_valid_merchant_candidate(candidate: str) -> bool:
    lowered = candidate.strip().lower()
    if len(lowered) < 2 or lowered in {"you", "rs", "inr", "upi", "bank", "card"}:
        return False
    if lowered.startswith(("your ", "a/c", "account", "rs ", "inr ", "the ", "our ")):
        return False
    if _BOILERPLATE_MERCHANT_RE.search(lowered):
        return False
    return True

_DATE_FORMATS = (
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d-%m-%y",
    "%d/%m/%y",
    "%Y-%m-%d",
    "%d %b %Y",
    "%d-%b-%Y",
    "%d %B %Y",
    "%d %b %y",
)


class ExtractedTransactionCandidate(BaseModel):
    """Structured transaction attributes extracted from a financial record."""

    amount: Decimal | None = None
    currency: str = "INR"
    direction: Literal["debit", "credit"] | None = None
    kind: Literal["expense", "income", "transfer", "card_payment", "refund"] | None = None
    occurred_at: datetime | None = None
    merchant_name: str | None = None
    payment_method: (
        Literal[
            "cash",
            "upi",
            "credit_card",
            "debit_card",
            "net_banking",
            "auto_debit",
            "bank_transfer",
        ]
        | None
    ) = None
    account_hint: str | None = None
    reference_number: str | None = None
    due_date: date | None = None
    total_due: Decimal | None = None
    minimum_due: Decimal | None = None
    available_balance: Decimal | None = None
    extraction_method: AmountType = "deterministic"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


def _parse_decimal(raw: str | None) -> Decimal | None:
    if not raw:
        return None
    cleaned = raw.replace(",", "").strip()
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    return value if value > 0 else None


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    normalized = re.sub(r"\s+", " ", raw.strip())
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(normalized, fmt).date()
        except ValueError:
            continue
    return None


def _infer_direction_and_kind(
    classification: EmailClassification,
    text: str,
) -> tuple[
    Literal["debit", "credit"] | None,
    Literal["expense", "income", "transfer", "card_payment", "refund"] | None,
]:
    lower = text.lower()
    if classification == EmailClassification.REFUND:
        return "credit", "refund"
    if classification == EmailClassification.SALARY:
        return "credit", "income"
    if "credit card bill" in lower or "card payment" in lower:
        direction: Literal["debit", "credit"] = (
            "credit" if "received" in lower or "credited" in lower else "debit"
        )
        return direction, "card_payment"
    if re.search(r"\b(?:credited|received|deposited)\b", lower):
        return "credit", "income"
    if re.search(r"\b(?:debited|spent|paid|charged|withdrawn|purchase)\b", lower):
        return "debit", "expense"
    if classification in {EmailClassification.CARD_ALERT, EmailClassification.ORDER_RECEIPT}:
        return "debit", "expense"
    return None, None


def _infer_payment_method(
    classification: EmailClassification,
    text: str,
) -> (
    Literal[
        "cash",
        "upi",
        "credit_card",
        "debit_card",
        "net_banking",
        "auto_debit",
        "bank_transfer",
    ]
    | None
):
    lower = text.lower()
    if "auto-debit" in lower or "autopay" in lower or "nach" in lower:
        return "auto_debit"
    if classification == EmailClassification.CARD_ALERT or "credit card" in lower:
        return "credit_card"
    if "debit card" in lower or "atm" in lower or "pos" in lower:
        return "debit_card"
    if classification == EmailClassification.UPI_ALERT or "upi" in lower or "vpa" in lower:
        return "upi"
    if any(tok in lower for tok in ("neft", "imps", "rtgs", "netbanking", "net banking")):
        return "net_banking"
    if classification == EmailClassification.BANK_ALERT:
        return "bank_transfer"
    return None


def extract_transaction_deterministic(
    record: RawFinancialRecord,
) -> ExtractedTransactionCandidate:
    """Extract transaction fields from a classified RawFinancialRecord using regex rules."""
    text = f"{record.subject}\n{record.raw_content or record.snippet or ''}".strip()

    amount: Decimal | None = None
    for pattern in _PRIMARY_AMOUNT_PATTERNS:
        match = pattern.search(text)
        if match:
            amount = _parse_decimal(match.group(1))
            if amount is not None:
                break

    total_due_match = _TOTAL_DUE_RE.search(text)
    total_due = _parse_decimal(total_due_match.group(1)) if total_due_match else None

    min_due_match = _MIN_DUE_RE.search(text)
    minimum_due = _parse_decimal(min_due_match.group(1)) if min_due_match else None

    if amount is None and total_due is not None:
        amount = total_due

    bal_match = _AVL_BAL_RE.search(text)
    available_balance = _parse_decimal(bal_match.group(1)) if bal_match else None

    due_match = _DUE_DATE_RE.search(text)
    due_date = _parse_date(due_match.group(1)) if due_match else None

    acc_match = _ACCOUNT_HINT_RE.search(text) or _MASKED_DIGITS_RE.search(text)
    account_hint = acc_match.group(1) if acc_match else None

    ref_match = _REF_RE.search(text)
    reference_number = ref_match.group(1) if ref_match else None

    merchant_name: str | None = None
    for pat in _MERCHANT_PATTERNS:
        for match in pat.finditer(text):
            candidate = re.sub(r"\s+", " ", match.group(1)).strip(" -:/")
            if _is_valid_merchant_candidate(candidate):
                merchant_name = candidate[:160]
                break
        if merchant_name is not None:
            break

    if record.classification == EmailClassification.STATEMENT:
        occurred_at = (
            record.received_at.replace(tzinfo=UTC)
            if record.received_at.tzinfo is None
            else record.received_at.astimezone(UTC)
        )
        return ExtractedTransactionCandidate(
            amount=None,
            currency="INR",
            direction=None,
            kind=None,
            occurred_at=occurred_at,
            merchant_name=None,
            payment_method="credit_card" if "card" in text.lower() else None,
            account_hint=account_hint,
            reference_number=None,
            due_date=due_date,
            total_due=total_due,
            minimum_due=minimum_due,
            available_balance=available_balance,
            extraction_method="deterministic",
            confidence=0.85 if (account_hint or total_due or due_date) else 0.5,
        )

    direction, kind = _infer_direction_and_kind(record.classification, text)
    payment_method = _infer_payment_method(record.classification, text)

    score = 0.0
    if amount is not None:
        score += 0.45
    if direction is not None:
        score += 0.20
    if payment_method is not None:
        score += 0.15
    if merchant_name is not None or account_hint is not None:
        score += 0.10
    if reference_number is not None or due_date is not None:
        score += 0.10

    occurred_at = (
        record.received_at.replace(tzinfo=UTC)
        if record.received_at.tzinfo is None
        else record.received_at.astimezone(UTC)
    )

    return ExtractedTransactionCandidate(
        amount=amount,
        currency="INR",
        direction=direction,
        kind=kind,
        occurred_at=occurred_at,
        merchant_name=merchant_name,
        payment_method=payment_method,
        account_hint=account_hint,
        reference_number=reference_number,
        due_date=due_date,
        total_due=total_due,
        minimum_due=minimum_due,
        available_balance=available_balance,
        extraction_method="deterministic",
        confidence=round(min(score, 1.0), 3),
    )


class TransactionExtractionService:
    """Extracts structured transaction candidates from classified RawFinancialRecord rows."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        llm_client: GroqLLMClient | None = None,
    ) -> None:
        self.session = session
        self.record_repo = RawFinancialRecordRepository(session)
        self.llm_client = llm_client or GroqLLMClient()

    async def extract_for_record(
        self,
        record: RawFinancialRecord,
        *,
        use_llm_fallback: bool = False,
    ) -> RawFinancialRecord:
        """Extract transaction data for one classified RawFinancialRecord."""
        if record.classification == EmailClassification.IGNORED:
            record.processing_status = RecordProcessingStatus.IGNORED
            return record

        candidate = extract_transaction_deterministic(record)
        needs_llm = (
            candidate.amount is None
            or candidate.merchant_name is None
            or candidate.confidence < 0.85
            or record.classification
            in {
                EmailClassification.ORDER_RECEIPT,
                EmailClassification.OTHER,
            }
        )

        if (
            use_llm_fallback
            and needs_llm
            and record.classification != EmailClassification.STATEMENT
            and self.llm_client.is_configured
        ):
            is_tx, enriched = await self._enrich_with_llm(record, candidate)
            if not is_tx:
                record.classification = EmailClassification.IGNORED
                record.classification_reason = "llm_non_transaction_filtered"
                record.processing_status = RecordProcessingStatus.IGNORED
                record.extracted_payload = None
                record.error_message = None
                return record
            candidate = enriched

        record.extracted_payload = candidate.model_dump(mode="json")
        record.processing_status = RecordProcessingStatus.EXTRACTED
        record.error_message = None
        return record

    async def _enrich_with_llm(
        self,
        record: RawFinancialRecord,
        base: ExtractedTransactionCandidate,
    ) -> tuple[bool, ExtractedTransactionCandidate]:
        system_prompt = (
            "You classify and extract structured financial transaction data from emails. "
            "Set is_financial_transaction=false for marketing promos, split-bill ads, newsletters, "
            "webinars, OTP codes, mutual fund commentary, or emails that do NOT represent a real "
            "monetary payment, debit, credit, transfer, refund, or invoice/bill charge. "
            "Return JSON with keys: is_financial_transaction (boolean), "
            "amount (number or null), currency (3-letter code), "
            "direction ('debit'|'credit'|null), "
            "kind ('expense'|'income'|'transfer'|'card_payment'|'refund'|null), "
            "merchant_name (clean brand/payee name or null, never a date), "
            "payment_method ('upi'|'credit_card'|'debit_card'|'net_banking'|"
            "'auto_debit'|'bank_transfer'|null), "
            "account_hint (last 4 digits string or null), reference_number (string or null)."
        )
        body = (record.raw_content or record.snippet or "")[:3000]
        user_prompt = (
            f"Classification: {record.classification.value}\n"
            f"From: {record.sender}\n"
            f"Subject: {record.subject}\n"
            f"Body:\n{body}"
        )
        llm_data = await self.llm_client.complete_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

        if llm_data.get("is_financial_transaction") is False:
            return False, base

        merged = base.model_copy(deep=True)
        if merged.amount is None and llm_data.get("amount") is not None:
            merged.amount = _parse_decimal(str(llm_data["amount"]))
        if merged.direction is None and llm_data.get("direction") in {"debit", "credit"}:
            merged.direction = llm_data["direction"]
        if merged.kind is None and llm_data.get("kind") in {
            "expense",
            "income",
            "transfer",
            "card_payment",
            "refund",
        }:
            merged.kind = llm_data["kind"]
        if isinstance(llm_data.get("merchant_name"), str):
            clean_llm_merch = llm_data["merchant_name"].strip()[:160]
            if clean_llm_merch and (merged.merchant_name is None or base.confidence < 0.85):
                merged.merchant_name = clean_llm_merch
        if merged.payment_method is None and llm_data.get("payment_method") in {
            "upi",
            "credit_card",
            "debit_card",
            "net_banking",
            "auto_debit",
            "bank_transfer",
        }:
            merged.payment_method = llm_data["payment_method"]
        if merged.account_hint is None and isinstance(llm_data.get("account_hint"), str):
            merged.account_hint = llm_data["account_hint"].strip()[:16] or None
        if merged.reference_number is None and isinstance(llm_data.get("reference_number"), str):
            merged.reference_number = llm_data["reference_number"].strip()[:64] or None

        merged.extraction_method = "hybrid" if base.amount is not None else "llm_groq"
        merged.confidence = max(merged.confidence, 0.8 if merged.amount is not None else 0.35)
        return True, merged

    async def extract_pending_records(
        self,
        user_id: uuid.UUID,
        *,
        connection_id: uuid.UUID | None = None,
        limit: int = 100,
        use_llm_fallback: bool = False,
    ) -> list[RawFinancialRecord]:
        """Extract transaction candidates for all ``classified`` records."""
        classified = await self.record_repo.list_pending_for_stage(
            user_id,
            processing_status=RecordProcessingStatus.CLASSIFIED,
            connection_id=connection_id,
            limit=limit,
        )
        for record in classified:
            try:
                await self.extract_for_record(record, use_llm_fallback=use_llm_fallback)
            except Exception as exc:
                record.processing_status = RecordProcessingStatus.FAILED
                record.retry_count += 1
                record.error_message = str(exc)

        if classified:
            await self.session.commit()
        return classified

    async def retry_failed_records(
        self,
        user_id: uuid.UUID,
        *,
        connection_id: uuid.UUID | None = None,
        max_retries: int = 3,
        limit: int = 100,
        use_llm_fallback: bool = False,
    ) -> list[RawFinancialRecord]:
        """Retry extraction on previously failed raw records."""
        failed = await self.record_repo.list_failed_for_retry(
            user_id,
            connection_id=connection_id,
            max_retries=max_retries,
            limit=limit,
        )
        for record in failed:
            try:
                await self.extract_for_record(record, use_llm_fallback=use_llm_fallback)
            except Exception as exc:
                record.processing_status = RecordProcessingStatus.FAILED
                record.retry_count += 1
                record.error_message = str(exc)

        if failed:
            await self.session.commit()
        return failed
