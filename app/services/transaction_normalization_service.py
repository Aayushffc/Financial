"""Transaction normalization service for descriptions, merchants, types, dates, and refs."""

import re
import uuid
from datetime import UTC, date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError, NotFoundError
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionDirection,
    TransactionKind,
)
from app.models.user import User
from app.repositories.raw_financial_record_repository import RawFinancialRecordRepository
from app.repositories.transaction_repository import (
    TransactionRepository,
    TransactionSourceRepository,
)
from app.schemas.normalization import (
    NormalizedTransactionResult,
    TransactionNormalizeApplyRequest,
    TransactionNormalizeRequest,
)
from app.schemas.transaction import TransactionResponse
from app.services.transaction_service import _serialize_transaction

_CURRENCY_ALIASES: dict[str, str] = {
    "₹": "INR",
    "rs": "INR",
    "rs.": "INR",
    "inr": "INR",
    "rupee": "INR",
    "rupees": "INR",
    "$": "USD",
    "us$": "USD",
    "usd": "USD",
    "€": "EUR",
    "eur": "EUR",
    "£": "GBP",
    "gbp": "GBP",
    "aed": "AED",
    "dhs": "AED",
    "sgd": "SGD",
    "s$": "SGD",
}

_DIRECTION_DEBIT_ALIASES: frozenset[str] = frozenset(
    {"dr", "debit", "debited", "withdrawal", "withdrawn", "spent", "purchase", "charge", "outflow"}
)
_DIRECTION_CREDIT_ALIASES: frozenset[str] = frozenset(
    {"cr", "credit", "credited", "deposit", "deposited", "received", "refund", "reversal", "inflow"}
)

_KIND_ALIASES: dict[str, TransactionKind] = {
    "expense": TransactionKind.EXPENSE,
    "purchase": TransactionKind.EXPENSE,
    "spend": TransactionKind.EXPENSE,
    "bill": TransactionKind.EXPENSE,
    "income": TransactionKind.INCOME,
    "salary": TransactionKind.INCOME,
    "payroll": TransactionKind.INCOME,
    "dividend": TransactionKind.INCOME,
    "interest": TransactionKind.INCOME,
    "stipend": TransactionKind.INCOME,
    "transfer": TransactionKind.TRANSFER,
    "self_transfer": TransactionKind.TRANSFER,
    "self transfer": TransactionKind.TRANSFER,
    "neft": TransactionKind.TRANSFER,
    "imps": TransactionKind.TRANSFER,
    "rtgs": TransactionKind.TRANSFER,
    "card_payment": TransactionKind.CARD_PAYMENT,
    "card payment": TransactionKind.CARD_PAYMENT,
    "cc_payment": TransactionKind.CARD_PAYMENT,
    "credit_card_payment": TransactionKind.CARD_PAYMENT,
    "bill_payment": TransactionKind.CARD_PAYMENT,
    "refund": TransactionKind.REFUND,
    "cashback": TransactionKind.REFUND,
    "reversal": TransactionKind.REFUND,
}

_PAYMENT_METHOD_ALIASES: dict[str, PaymentMethod] = {
    "upi": PaymentMethod.UPI,
    "gpay": PaymentMethod.UPI,
    "google pay": PaymentMethod.UPI,
    "phonepe": PaymentMethod.UPI,
    "paytm": PaymentMethod.UPI,
    "bhim": PaymentMethod.UPI,
    "vpa": PaymentMethod.UPI,
    "credit_card": PaymentMethod.CREDIT_CARD,
    "credit card": PaymentMethod.CREDIT_CARD,
    "cc": PaymentMethod.CREDIT_CARD,
    "card": PaymentMethod.CREDIT_CARD,
    "debit_card": PaymentMethod.DEBIT_CARD,
    "debit card": PaymentMethod.DEBIT_CARD,
    "dc": PaymentMethod.DEBIT_CARD,
    "pos": PaymentMethod.DEBIT_CARD,
    "net_banking": PaymentMethod.NET_BANKING,
    "net banking": PaymentMethod.NET_BANKING,
    "netbanking": PaymentMethod.NET_BANKING,
    "internet banking": PaymentMethod.NET_BANKING,
    "bank_transfer": PaymentMethod.BANK_TRANSFER,
    "bank transfer": PaymentMethod.BANK_TRANSFER,
    "neft": PaymentMethod.BANK_TRANSFER,
    "imps": PaymentMethod.BANK_TRANSFER,
    "rtgs": PaymentMethod.BANK_TRANSFER,
    "auto_debit": PaymentMethod.AUTO_DEBIT,
    "auto debit": PaymentMethod.AUTO_DEBIT,
    "nach": PaymentMethod.AUTO_DEBIT,
    "ach": PaymentMethod.AUTO_DEBIT,
    "ecs": PaymentMethod.AUTO_DEBIT,
    "mandate": PaymentMethod.AUTO_DEBIT,
    "cash": PaymentMethod.CASH,
    "atm": PaymentMethod.CASH,
}

_GATEWAY_PREFIXES_RE = re.compile(
    r"^(?:upi|pos|ecom|imps|neft|rtgs|ach|nach|ecs|payu|razorpay|cashfree|billdesk|vpa)"
    r"(?:[/\-*\s_:]+)",
    re.IGNORECASE,
)
_VPA_RE = re.compile(r"\b[a-zA-Z0-9._-]+@[a-zA-Z0-9.-]+\b")
_REF_PATTERNS: tuple[re.Pattern[str], ...] = ( 
    re.compile(
        r"(?:upi\s+(?:ref(?:\s*no\.?)?|rrn|id|txn)|utr|rrn|"
        r"ref(?:erence)?\s*(?:no\.?|id|#)|txn\s*(?:id|no\.?)|auth\s*code)"
        r"[:/\s#-]*([A-Za-z0-9]{6,32})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:UPI|IMPS|NEFT|RTGS)/(?:DR|CR|P2A|P2M)/([A-Za-z0-9]{8,24})(?:/|$)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:NEFT|IMPS|RTGS)-(?:DR|CR)-([A-Z0-9]{8,24})(?:-|$)",
        re.IGNORECASE,
    ),
)
_ACCOUNT_HINT_RE = re.compile(
    r"(?:(?:a/c|acct|account|card)\s*(?:no\.?|ending(?:\s+with)?)?\s*|[*xX]{2,}-?)(\d{4})\b",
    re.IGNORECASE,
)
_MASKED_PAN_RE = re.compile(r"\b\d{4}[*xX]{4,8}\d{4}\b|\b[*xX]{2,}\d{4}\b")
_TRAILING_STORE_ID_RE = re.compile(r"(?:\s*[#*]\s*[A-Za-z0-9-]+)+$")
_DOMAIN_SUFFIX_RE = re.compile(r"\.(?:com|in|co\.in|net|org)\b", re.IGNORECASE)
_IFSC_RE = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")
_BOILERPLATE_MERCHANT_RE = re.compile(
    r"\b(?:help you|inform you|read secure|secure banking|preferred language|"
    r"more opportunities|service to you|protect your|check your|"
    r"transaction details|is credited|debited by)\b",
    re.IGNORECASE,
)
_BANK_NOISE_TOKENS: frozenset[str] = frozenset(
    {
        "upi",
        "dr",
        "cr",
        "p2a",
        "p2m",
        "pos",
        "ecom",
        "neft",
        "imps",
        "rtgs",
        "ach",
        "nach",
        "ecs",
        "txn",
        "ref",
        "utr",
        "rrn",
        "in",
        "ind",
        "hdfc",
        "icici",
        "sbi",
        "axis",
        "kotak",
        "yesbank",
        "pay",
    }
)
_ACRONYM_TOKENS: frozenset[str] = frozenset({"emi", "upi", "atm", "neft", "rtgs", "imps", "tv"})
_BRAND_OVERRIDES: dict[str, str] = {
    "amzn": "Amazon",
    "amzn mktp": "Amazon",
    "amazon": "Amazon",
    "amazon pay": "Amazon Pay",
    "amazon india": "Amazon India",
    "swiggy": "Swiggy",
    "zomato": "Zomato",
    "uber": "Uber",
    "ola": "Ola",
    "netflix": "Netflix",
    "flipkart": "Flipkart",
    "bigbasket": "BigBasket",
    "blinkit": "Blinkit",
    "zepto": "Zepto",
    "spotify": "Spotify",
    "starbucks": "Starbucks",
}

_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d-%m-%y",
    "%d/%m/%y",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d %B %Y",
    "%d-%b-%y",
    "%d %b %y",
    "%Y-%m-%d %H:%M:%S",
    "%d-%m-%Y %H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
)


def normalize_currency(raw_currency: str | None, *, raw_text: str | None = None) -> str:
    """Standardize currency symbols or aliases into an uppercase 3-letter ISO-4217 code."""
    candidate = (raw_currency or "").strip()
    if candidate:
        mapped = _CURRENCY_ALIASES.get(candidate.lower())
        if mapped:
            return mapped
        upper = candidate.upper()
        if len(upper) == 3 and upper.isalpha():
            return upper
        raise DomainValidationError(f"Unsupported or invalid currency: {raw_currency}")

    if raw_text:
        lowered = raw_text.lower()
        if "₹" in raw_text or re.search(r"\b(?:rs\.?|inr)\b", lowered):
            return "INR"
        if "$" in raw_text or re.search(r"\busd\b", lowered):
            return "USD"
        if "€" in raw_text or re.search(r"\beur\b", lowered):
            return "EUR"
        if "£" in raw_text or re.search(r"\bgbp\b", lowered):
            return "GBP"
    return "INR"


def normalize_amount(raw_amount: Decimal | str | int | float | None) -> Decimal | None:
    """Parse raw numeric/formatted currency amounts into a 2-decimal ``Decimal``."""
    if raw_amount is None:
        return None
    if isinstance(raw_amount, Decimal):
        quantized = raw_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if quantized <= 0:
            raise DomainValidationError("Transaction amount must be positive")
        return quantized
    if isinstance(raw_amount, int | float):
        dec = Decimal(str(raw_amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if dec <= 0:
            raise DomainValidationError("Transaction amount must be positive")
        return dec

    cleaned = raw_amount.strip()
    for sym in ("₹", "$", "€", "£", "/-"):
        cleaned = cleaned.replace(sym, "")
    cleaned = re.sub(
        r"\b(?:rs\.?|inr|usd|eur|gbp)(?=\s|\d|$)",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = cleaned.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise DomainValidationError(f"Invalid transaction amount: {raw_amount}") from exc
    if dec <= 0:
        raise DomainValidationError("Transaction amount must be positive")
    return dec


def normalize_datetime(
    raw_value: datetime | date | str | None,
    *,
    default_tz: str = "UTC",
) -> datetime | None:
    """Normalize dates, naive datetimes, and formatted timestamps into UTC ``datetime``."""
    if raw_value is None:
        return None
    try:
        tz_info: ZoneInfo | timezone = UTC if default_tz.upper() == "UTC" else ZoneInfo(default_tz)
    except ZoneInfoNotFoundError as exc:
        raise DomainValidationError(f"Unknown timezone: {default_tz}") from exc

    if isinstance(raw_value, datetime):
        dt = raw_value if raw_value.tzinfo is not None else raw_value.replace(tzinfo=tz_info)
        return dt.astimezone(UTC)
    if isinstance(raw_value, date):
        return datetime(raw_value.year, raw_value.month, raw_value.day, tzinfo=tz_info).astimezone(
            UTC
        )

    text = raw_value.strip()
    if not text:
        return None
    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz_info)
        return parsed.astimezone(UTC)
    except ValueError:
        pass

    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.replace(tzinfo=tz_info).astimezone(UTC)
        except ValueError:
            continue

    raise DomainValidationError(f"Unrecognized date format: {raw_value}")


def extract_reference_number(text: str | None) -> str | None:
    """Extract a bank/UPI/card reference number (UTR, RRN, UPI Ref, Txn ID) from raw text."""
    if not text:
        return None
    for pattern in _REF_PATTERNS:
        match = pattern.search(text)
        if match:
            candidate = match.group(1).strip()
            if len(candidate) >= 6 and any(ch.isdigit() for ch in candidate):
                return candidate.upper()
    return None


def extract_account_hint(text: str | None) -> str | None:
    """Extract trailing 4 masked account/card digits when present in raw text."""
    if not text:
        return None
    match = _ACCOUNT_HINT_RE.search(text)
    if match:
        return match.group(1)
    return None


def _smart_title(text: str) -> str:
    """Convert noisy uppercase bank text into clean title case preserving acronyms."""
    words: list[str] = []
    for tok in text.split():
        lower = tok.lower()
        if lower in _ACRONYM_TOKENS:
            words.append(lower.upper())
        else:
            words.append(lower.capitalize())
    return " ".join(words)


def clean_merchant_name(
    raw_merchant: str | None,
    *,
    fallback_text: str | None = None,
) -> str | None:
    """Clean noisy merchant strings (UPI VPAs, POS prefixes, store codes) into a canonical name."""
    candidate = (raw_merchant or "").strip()
    if not candidate and fallback_text:
        candidate = _infer_merchant_from_description(fallback_text) or ""
    if not candidate:
        return None

    cleaned = _VPA_RE.sub(" ", candidate)
    cleaned = _MASKED_PAN_RE.sub(" ", cleaned)
    cleaned = _IFSC_RE.sub(" ", cleaned)
    cleaned = _DOMAIN_SUFFIX_RE.sub("", cleaned)

    for _ in range(3):
        updated = _GATEWAY_PREFIXES_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated

    if "*" in cleaned:
        left, right = cleaned.split("*", 1)
        left_s = left.strip()
        right_s = right.strip()
        # Keep right side only if it's a readable brand word rather than a store/city/order token.
        if left_s.lower() in ("amzn mktp", "amazon", "payu", "razorpay", "cashfree"):
            cleaned = left_s
        elif right_s and not any(ch.isdigit() for ch in right_s) and len(left_s) < 4:
            cleaned = right_s
        else:
            cleaned = left_s

    cleaned = _TRAILING_STORE_ID_RE.sub("", cleaned)
    cleaned = re.sub(r"[/|_-]+", " ", cleaned)
    cleaned = re.sub(r"\b\d{5,}\b", " ", cleaned)

    tokens = [
        tok
        for tok in cleaned.split()
        if tok.lower() not in {"in", "ind", "bangalore", "bengaluru", "mumbai", "delhi", "gurgaon"}
    ]
    cleaned = " ".join(tokens).strip()
    if not cleaned or _BOILERPLATE_MERCHANT_RE.search(cleaned):
        return None

    lowered = cleaned.lower()
    if lowered in _BRAND_OVERRIDES:
        return _BRAND_OVERRIDES[lowered]
    for prefix, override in _BRAND_OVERRIDES.items():
        if lowered.startswith(f"{prefix} ") and len(lowered) <= len(prefix) + 5:
            return override
    return _smart_title(cleaned)


def _is_reference_token(token: str) -> bool:
    """Return True for numeric or alphanumeric UTR/RRN/transaction-ref tokens."""
    compact = token.replace(" ", "")
    if compact.isdigit():
        return True
    return " " not in token and len(compact) >= 8 and sum(ch.isdigit() for ch in compact) >= 4


def _infer_merchant_from_description(description: str) -> str | None:
    """Attempt to isolate a merchant/counterparty segment from structured bank narration."""
    stripped = _VPA_RE.sub(" ", description)
    stripped = _IFSC_RE.sub(" ", stripped)
    stripped = _MASKED_PAN_RE.sub(" ", stripped)

    if "/" in stripped:
        parts = [p.strip() for p in stripped.split("/") if p.strip()]
        meaningful = [
            p
            for p in parts
            if p.lower() not in _BANK_NOISE_TOKENS
            and not _is_reference_token(p)
            and len(p) >= 2
        ]
        if meaningful:
            return meaningful[0]

    if "-" in stripped and stripped.upper().startswith(("NEFT", "IMPS", "RTGS", "ACH")):
        parts = [p.strip() for p in stripped.split("-") if p.strip()]
        meaningful = [
            p
            for p in parts
            if p.lower() not in _BANK_NOISE_TOKENS
            and not _is_reference_token(p)
            and len(p) >= 2
        ]
        if meaningful:
            return meaningful[0]
    return None


def normalize_description(
    raw_description: str | None,
    *,
    cleaned_merchant: str | None = None,
    kind: TransactionKind | None = None,
    payment_method: PaymentMethod | None = None,
) -> str:
    """Build a clean, readable description while leaving the caller's original text intact."""
    raw = (raw_description or "").strip()
    if not raw:
        if cleaned_merchant and payment_method == PaymentMethod.UPI:
            return f"UPI payment to {cleaned_merchant}"
        if cleaned_merchant:
            return cleaned_merchant
        return ""

    # Check structured narration first.
    if "/" in raw or raw.upper().startswith(("NEFT-", "IMPS-", "RTGS-", "ACH-", "POS ")):
        tokens_source = raw
        tokens_source = _VPA_RE.sub(" ", tokens_source)
        tokens_source = _MASKED_PAN_RE.sub(" ", tokens_source)
        tokens_source = _IFSC_RE.sub(" ", tokens_source)
        for pattern in _REF_PATTERNS:
            tokens_source = pattern.sub(" ", tokens_source)
        tokens_source = re.sub(r"[/|_-]+", " ", tokens_source)
        tokens_source = re.sub(r"\b\d{6,}\b", " ", tokens_source)
        cleaned_words = [
            word
            for word in tokens_source.split()
            if word.lower() not in {"dr", "cr", "p2a", "p2m", "pos", "ecom"}
        ]
        candidate_text = " ".join(cleaned_words).strip()
        if cleaned_merchant:
            if payment_method == PaymentMethod.UPI:
                return f"UPI payment to {cleaned_merchant}"
            if kind == TransactionKind.REFUND:
                return f"Refund from {cleaned_merchant}"
            if kind == TransactionKind.INCOME and "salary" in raw.lower():
                return f"Salary credit from {cleaned_merchant}"
            if kind == TransactionKind.TRANSFER:
                return f"Transfer - {cleaned_merchant}"
        if candidate_text:
            return _smart_title(candidate_text)

    normalized = _MASKED_PAN_RE.sub("", raw)
    normalized = re.sub(r"\s+", " ", normalized).strip(" -/|:")
    if cleaned_merchant and len(normalized) < 4:
        return cleaned_merchant
    return normalized or (cleaned_merchant or raw)


def standardize_direction(
    raw_direction: str | None,
    *,
    raw_text: str | None = None,
    raw_kind: str | None = None,
) -> TransactionDirection | None:
    """Normalize transaction direction aliases into ``DEBIT`` or ``CREDIT``."""
    if raw_direction:
        token = raw_direction.strip().lower()
        if token in _DIRECTION_DEBIT_ALIASES:
            return TransactionDirection.DEBIT
        if token in _DIRECTION_CREDIT_ALIASES:
            return TransactionDirection.CREDIT
        raise DomainValidationError(f"Unrecognized transaction direction: {raw_direction}")

    combined = f"{raw_kind or ''} {raw_text or ''}".lower()
    if re.search(r"\b(?:refund|credited|salary|cashback|deposited|received)\b", combined):
        return TransactionDirection.CREDIT
    if re.search(r"\b(?:debited|spent|paid|withdrawn|purchase|charged)\b", combined):
        return TransactionDirection.DEBIT
    if "/cr/" in combined or "-cr-" in combined:
        return TransactionDirection.CREDIT
    if "/dr/" in combined or "-dr-" in combined:
        return TransactionDirection.DEBIT
    return None


def standardize_kind(
    raw_kind: str | None,
    *,
    direction: TransactionDirection | None = None,
    raw_text: str | None = None,
) -> TransactionKind | None:
    """Normalize semantic transaction kinds (expense, income, transfer, card_payment, refund)."""
    if raw_kind:
        token = raw_kind.strip().lower().replace("-", "_")
        if token in _KIND_ALIASES:
            return _KIND_ALIASES[token]
        raise DomainValidationError(f"Unrecognized transaction kind: {raw_kind}")

    text = (raw_text or "").lower()
    if re.search(r"\b(?:refund|reversal|cashback|returned)\b", text):
        return TransactionKind.REFUND
    if re.search(r"\b(?:card\s+bill|credit\s+card\s+payment|cc\s+bill|cred\s+club)\b", text):
        return TransactionKind.CARD_PAYMENT
    if re.search(r"\b(?:salary|payroll|dividend|interest\s+credit|stipend)\b", text):
        return TransactionKind.INCOME
    if re.search(r"\b(?:self\s+transfer|own\s+account)\b", text):
        return TransactionKind.TRANSFER
    if direction == TransactionDirection.CREDIT:
        return TransactionKind.INCOME
    if direction == TransactionDirection.DEBIT:
        return TransactionKind.EXPENSE
    return None


def standardize_payment_method(
    raw_method: str | None,
    *,
    raw_text: str | None = None,
) -> PaymentMethod | None:
    """Normalize payment method strings and cues into canonical ``PaymentMethod`` enum."""
    if raw_method:
        token = raw_method.strip().lower().replace("-", "_")
        if token in _PAYMENT_METHOD_ALIASES:
            return _PAYMENT_METHOD_ALIASES[token]
        raise DomainValidationError(f"Unrecognized payment method: {raw_method}")

    text = (raw_text or "").lower()
    if "upi" in text or _VPA_RE.search(text):
        return PaymentMethod.UPI
    if re.search(r"\b(?:credit\s+card|visa|mastercard|amex|rupay)\b", text):
        return PaymentMethod.CREDIT_CARD
    if re.search(r"\b(?:debit\s+card|pos)\b", text):
        return PaymentMethod.DEBIT_CARD
    if re.search(r"\b(?:nach|ach|ecs|auto[-\s]?debit|mandate)\b", text):
        return PaymentMethod.AUTO_DEBIT
    if re.search(r"\b(?:neft|rtgs|imps)\b", text):
        return PaymentMethod.BANK_TRANSFER
    if re.search(r"\b(?:net\s*banking|internet\s+banking)\b", text):
        return PaymentMethod.NET_BANKING
    if re.search(r"\b(?:cash|atm\s+withdrawal)\b", text):
        return PaymentMethod.CASH
    return None


def normalize_transaction_data(
    payload: TransactionNormalizeRequest,
) -> NormalizedTransactionResult:
    """Statelessly normalize a raw transaction input while preserving the original description."""
    notes: list[str] = []
    original_description = payload.description or ""
    raw_merchant = payload.merchant_name.strip() if payload.merchant_name else None

    combined_text = " ".join(part for part in (original_description, raw_merchant or "") if part)

    currency = normalize_currency(payload.currency, raw_text=combined_text)
    if (payload.currency or "").strip() != currency:
        notes.append(f"currency standardized to {currency}")

    amount = normalize_amount(payload.amount)
    occurred_at = normalize_datetime(payload.occurred_at)
    if occurred_at is not None:
        notes.append("timestamp normalized to UTC")

    direction = standardize_direction(
        payload.direction,
        raw_text=combined_text,
        raw_kind=payload.kind,
    )
    kind = standardize_kind(
        payload.kind,
        direction=direction,
        raw_text=combined_text,
    )
    payment_method = standardize_payment_method(
        payload.payment_method,
        raw_text=combined_text,
    )

    reference_number = (
        payload.reference_number.strip().upper()
        if payload.reference_number and payload.reference_number.strip()
        else extract_reference_number(original_description)
    )
    if reference_number and not payload.reference_number:
        notes.append("extracted reference_number from description")

    account_hint = extract_account_hint(original_description)
    cleaned_merchant = clean_merchant_name(
        raw_merchant,
        fallback_text=original_description,
    )
    if cleaned_merchant and cleaned_merchant != raw_merchant:
        notes.append("merchant name cleaned")

    normalized_desc = normalize_description(
        original_description,
        cleaned_merchant=cleaned_merchant,
        kind=kind,
        payment_method=payment_method,
    )
    if normalized_desc != original_description.strip():
        notes.append("description normalized while preserving original text")

    return NormalizedTransactionResult(
        original_description=original_description,
        normalized_description=normalized_desc,
        raw_merchant_name=raw_merchant,
        cleaned_merchant_name=cleaned_merchant,
        amount=amount,
        currency=currency,
        occurred_at=occurred_at,
        direction=direction,
        kind=kind,
        payment_method=payment_method,
        reference_number=reference_number,
        account_hint=account_hint,
        normalization_notes=notes,
    )


class TransactionNormalizationService:
    """Applies deterministic normalization to raw inputs, records, and ledger transactions."""

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the normalization service with session-bound repositories."""
        self.session = session
        self.tx_repo = TransactionRepository(session)
        self.source_repo = TransactionSourceRepository(session)
        self.raw_record_repo = RawFinancialRecordRepository(session)

    def normalize_payload(
        self,
        payload: TransactionNormalizeRequest,
    ) -> NormalizedTransactionResult:
        """Normalize arbitrary raw transaction payload synchronously."""
        return normalize_transaction_data(payload)

    async def normalize_raw_record(
        self,
        user: User,
        raw_record_id: uuid.UUID,
    ) -> NormalizedTransactionResult:
        """Normalize extracted fields and raw content of a stored ``RawFinancialRecord``."""
        record = await self.raw_record_repo.get_by_id_for_user(
            raw_record_id,
            user.id,
            include_attachments=False,
        )
        if record is None:
            raise NotFoundError("Raw financial record not found")

        extracted = record.extracted_payload or {}
        description = record.raw_content or record.subject or ""
        req = TransactionNormalizeRequest(
            description=description,
            merchant_name=(
                str(extracted["merchant_name"]) if extracted.get("merchant_name") else None
            ),
            amount=extracted.get("amount"),
            currency=str(extracted["currency"]) if extracted.get("currency") else None,
            occurred_at=extracted.get("occurred_at") or record.received_at,
            direction=str(extracted["direction"]) if extracted.get("direction") else None,
            kind=str(extracted["kind"]) if extracted.get("kind") else None,
            payment_method=(
                str(extracted["payment_method"]) if extracted.get("payment_method") else None
            ),
            reference_number=(
                str(extracted["reference_number"]) if extracted.get("reference_number") else None
            ),
            raw_metadata=dict(extracted),
        )
        return normalize_transaction_data(req)

    async def normalize_existing_transaction(
        self,
        user: User,
        transaction_id: uuid.UUID,
        options: TransactionNormalizeApplyRequest | None = None,
    ) -> TransactionResponse:
        """Normalize an existing ``Transaction`` while preserving its original description."""
        opts = options or TransactionNormalizeApplyRequest()
        tx: Transaction | None = await self.tx_repo.get_by_id_for_user(
            transaction_id,
            user.id,
            include_sources=True,
            include_account=True,
        )
        if tx is None:
            raise NotFoundError("Transaction not found")

        original_desc = tx.description
        req = TransactionNormalizeRequest(
            description=original_desc,
            merchant_name=tx.merchant_name,
            amount=tx.amount,
            currency=tx.currency,
            occurred_at=tx.occurred_at,
            direction=tx.direction.value,
            kind=tx.kind.value,
            payment_method=tx.payment_method.value,
        )
        result = normalize_transaction_data(req)

        if (
            opts.preserve_original_in_notes
            and original_desc
            and original_desc != result.normalized_description
        ):
            marker = f"Original description: {original_desc}"
            if not tx.notes:
                tx.notes = marker
            elif marker not in tx.notes:
                tx.notes = f"{tx.notes}\n{marker}"

        if result.normalized_description:
            tx.description = result.normalized_description
        if result.cleaned_merchant_name:
            tx.merchant_name = result.cleaned_merchant_name
        tx.currency = result.currency
        if result.occurred_at is not None:
            tx.occurred_at = result.occurred_at

        if opts.update_primary_source_reference and tx.sources:
            primary_sources = [src for src in tx.sources if src.is_primary] or [tx.sources[0]]
            primary = primary_sources[0]
            if not primary.raw_text and original_desc:
                primary.raw_text = original_desc
            if not primary.reference_number and result.reference_number:
                primary.reference_number = result.reference_number
            if not primary.extracted_account_hint and result.account_hint:
                primary.extracted_account_hint = result.account_hint

        await self.tx_repo.flush()
        await self.tx_repo.refresh(tx, attribute_names=["updated_at"])
        return _serialize_transaction(tx)
