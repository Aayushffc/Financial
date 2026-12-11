"""Generic CSV and password-capable PDF statement parser for banks and credit cards."""

from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.core.exceptions import DomainValidationError, ExternalServiceError
from app.infra.llm import GroqLLMClient
from app.models.statement import StatementType
from app.models.transaction import PaymentMethod, TransactionDirection

# ---------------------------------------------------------------------------
# IFSC & Institution recognition (supports Indian + global banks generically)
# ---------------------------------------------------------------------------
_IFSC_INSTITUTION_MAP: dict[str, str] = {
    "KKBK": "Kotak Mahindra Bank",
    "ICIC": "ICICI Bank",
    "HDFC": "HDFC Bank",
    "SBIN": "State Bank of India",
    "UTIB": "Axis Bank",
    "YESB": "Yes Bank",
    "IDFB": "IDFC First Bank",
    "AUBL": "AU Small Finance Bank",
    "INDB": "IndusInd Bank",
    "FDRL": "Federal Bank",
    "BARB": "Bank of Baroda",
    "PUNB": "Punjab National Bank",
    "CNRB": "Canara Bank",
    "UBIN": "Union Bank of India",
    "BKID": "Bank of India",
    "MAHB": "Bank of Maharashtra",
    "IOBA": "Indian Overseas Bank",
    "IDIB": "Indian Bank",
    "CITI": "Citibank",
    "HSBC": "HSBC Bank",
    "SCBL": "Standard Chartered Bank",
    "RATN": "RBL Bank",
    "KARB": "Karnataka Bank",
    "KVBL": "Karur Vysya Bank",
    "CBIN": "Central Bank of India",
    "AIRP": "Airtel Payments Bank",
    "JIOP": "Jio Payments Bank",
    "IPOS": "India Post Payments Bank",
}

_BRAND_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![a-z])kotak(?:\s+mahindra)?(?![a-z])", re.I), "Kotak Mahindra Bank"),
    (re.compile(r"(?<![a-z])icici(?![a-z])", re.I), "ICICI Bank"),
    (re.compile(r"(?<![a-z])hdfc(?![a-z])", re.I), "HDFC Bank"),
    (
        re.compile(r"(?<![a-z])(?:state\s+bank\s+of\s+india|sbi\s+card|sbi)(?![a-z])", re.I),
        "State Bank of India",
    ),
    (re.compile(r"(?<![a-z])axis(?:\s+bank)?(?![a-z])", re.I), "Axis Bank"),
    (re.compile(r"(?<![a-z])yes\s+bank(?![a-z])", re.I), "Yes Bank"),
    (re.compile(r"(?<![a-z])idfc(?:\s+first)?(?![a-z])", re.I), "IDFC First Bank"),
    (
        re.compile(r"(?<![a-z])au\s+(?:small\s+finance|bank)(?![a-z])", re.I),
        "AU Small Finance Bank",
    ),
    (re.compile(r"(?<![a-z])indusind(?![a-z])", re.I), "IndusInd Bank"),
    (re.compile(r"(?<![a-z])federal\s+bank(?![a-z])", re.I), "Federal Bank"),
    (re.compile(r"(?<![a-z])bank\s+of\s+baroda(?![a-z])", re.I), "Bank of Baroda"),
    (re.compile(r"(?<![a-z])punjab\s+national\s+bank(?![a-z])", re.I), "Punjab National Bank"),
    (re.compile(r"(?<![a-z])canara\s+bank(?![a-z])", re.I), "Canara Bank"),
    (re.compile(r"(?<![a-z])union\s+bank(?![a-z])", re.I), "Union Bank of India"),
    (re.compile(r"(?<![a-z])(?:american\s+express|amex)(?![a-z])", re.I), "American Express"),
    (re.compile(r"(?<![a-z])hsbc(?![a-z])", re.I), "HSBC Bank"),
    (re.compile(r"(?<![a-z])standard\s+chartered(?![a-z])", re.I), "Standard Chartered Bank"),
    (re.compile(r"(?<![a-z])citibank(?![a-z])", re.I), "Citibank"),
    (re.compile(r"(?<![a-z])rbl\s+bank(?![a-z])", re.I), "RBL Bank"),
)

_IFSC_RE = re.compile(r"\bIFSC(?:\s+Code)?[:\s-]*([A-Z]{4}0[A-Z0-9]{6})\b", re.I)
_ISSUER_CONTEXT_RE = re.compile(
    r"\b(?:base\s+branch|www\.|statement\s+of\s+(?:transactions|account)|"
    r"issued\s+by|bank\s+statement)\b",
    re.I,
)

_ACCOUNT_NO_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:account\s*(?:no\.?|number|#)|a/c\s*(?:no\.?|number|#)?|"
        r"card\s*(?:no\.?|number)|credit\s*card\s*(?:no\.?|number)?)"
        r"[:\s#-]*([X*x\d-]{4,24})",
        re.I,
    ),
    re.compile(r"\b(?:account|card)\s+ending\s+(?:in\s+)?(\d{4})\b", re.I),
)

_CURRENCY_WORD_MAP: dict[str, str] = {
    "INDIAN RUPEE": "INR",
    "INDIAN RUPEES": "INR",
    "RUPEES": "INR",
    "RS": "INR",
    "INR": "INR",
    "US DOLLAR": "USD",
    "USD": "USD",
    "EUR": "EUR",
    "EURO": "EUR",
    "GBP": "GBP",
    "SGD": "SGD",
    "AED": "AED",
}

_DATE_RE_TEXT = (
    r"(?:\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{4}[-/]\d{1,2}[-/]\d{1,2}|"
    r"\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{2,4}|"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4})"
)

_PERIOD_RANGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"(?:statement\s*(?:period|from)|for\s+the\s+period|period|account\s+statement)"
        rf"[:\s-]*({_DATE_RE_TEXT})\s*(?:to|-|–|—)\s*({_DATE_RE_TEXT})",
        re.I,
    ),
    re.compile(
        rf"^\s*({_DATE_RE_TEXT})\s*(?:-|–|to)\s*({_DATE_RE_TEXT})\s*$",
        re.I | re.M,
    ),
)

_OPENING_BAL_RE = re.compile(
    r"(?:opening|previous|prev\.?|beginning)\s+balance[:\s-]*(?:rs\.?|inr|₹)?\s*"
    r"(-?[\d,]+(?:\.\d{1,2})?)\s*(dr|cr)?",
    re.I,
)
_CLOSING_BAL_RE = re.compile(
    r"(?:closing\s+balance|ending\s+balance|total\s+(?:amount\s+)?due)"
    r"[:\s-]*(?:rs\.?|inr|₹)?\s*(-?[\d,]+(?:\.\d{1,2})?)\s*(dr|cr)?",
    re.I,
)
_MIN_DUE_RE = re.compile(
    r"(?:minimum\s+(?:amount\s+)?due|min\.?\s*due)[:\s-]*(?:rs\.?|inr|₹)?\s*"
    r"([\d,]+(?:\.\d{1,2})?)",
    re.I,
)
_CREDIT_LIMIT_RE = re.compile(
    r"(?:total\s+credit\s+limit|credit\s+limit)[:\s-]*(?:rs\.?|inr|₹)?\s*"
    r"([\d,]+(?:\.\d{1,2})?)",
    re.I,
)
_DUE_DATE_RE = re.compile(
    rf"(?:payment\s+due\s+date|due\s+date)[:\s-]*({_DATE_RE_TEXT})",
    re.I,
)
_HOLDER_NAME_RE = re.compile(
    r"(?:customer\s+name|account\s+holder(?:\s+name)?|card\s*holder(?:\s+name)?|name)"
    r"[:\s-]+([A-Za-z][A-Za-z .]{2,60})",
    re.I,
)
_ACCT_SUBTYPE_RE = re.compile(
    r"\b(?:account\s+type|a/c\s+type)[:\s-]*(savings|current|salary|checking|overdraft|credit\s*card)\b",
    re.I,
)
_SUMMARY_PAIR_RE = re.compile(
    r"(?:savings|current|salary)\s+account\s*\([A-Z]+\)\s*:\s*"
    r"(-?[\d,]+(?:\.\d{1,2})?)\s+(-?[\d,]+(?:\.\d{1,2})?)",
    re.I,
)

# Stop parsing PDF transaction table when narrative footers/legends begin
_PDF_STOP_SECTION_RE = re.compile(
    r"^\s*(?:End\s+of\s+Statement|Commonly\s+Used\s+Narrations|"
    r"Legends\s+for\s+transactions|Important\s+Information|"
    r"This\s+is\s+a\s+system\s+generated\s+(?:report|statement))",
    re.I,
)
_PDF_NOISE_LINE_RE = re.compile(
    r"^\s*(?:Page\s+\d+\s+of\s+\d+|Statement\s+Generated\s+on\b|"
    r"Never\s+share\s+your\s+(?:OTP|PIN|CVV)|www\.|"
    r"Please\s+call\s+from\s+your\s+registered|"
    r"Dial\s+your\s+Bank|"
    r"Account\s+Statement\s+\d{1,2}\s+\w+|\d+\s*$)",
    re.I,
)
_TABLE_HEADER_RE = re.compile(
    r"\b(?:date|transaction\s+date|txn\s+date)\b.*\b(?:description|remarks|particulars|narration)\b"
    r".*\b(?:withdrawal|debit|deposit|credit|amount|balance)\b",
    re.I,
)

# Row-level PDF parsing helpers
_ROW_START_RE = re.compile(
    rf"^\s*(?:(\d{{1,5}})\s+)?({_DATE_RE_TEXT})\b\s*(.*)$",
    re.I,
)
_OPENING_ROW_RE = re.compile(
    r"^\s*(?:[-–]\s+[-–]\s+)?Opening\s+Balance\b.*?(-?[\d,]+(?:\.\d{1,2})?)\s*$",
    re.I,
)
_AMOUNT_TOKEN_RE = re.compile(
    r"(?:(?<!\d)-)?\d{1,3}(?:,\d{2,3})*\.\d{2}(?:\s*(?:Cr|Dr))?|"
    r"(?:(?<!\d)-)?\d+\.\d{2}(?:\s*(?:Cr|Dr))?",
    re.I,
)
_REF_TOKEN_RE = re.compile(
    r"\b((?:UPI|NEFTINW|NEFT|IMPS|RTGS|ACH|NACH|ATM|ATW|ATL|CHQ|UTR|POS)[-/A-Z0-9]{4,32})\b|"
    r"\b(\d{10,18})\b",
    re.I,
)


@dataclass(slots=True)
class ParsedStatementLine:
    """Single normalized row parsed from a CSV or PDF statement."""

    row_index: int
    occurred_at: date
    description: str
    amount: Decimal
    direction: TransactionDirection
    balance: Decimal | None = None
    reference_number: str | None = None
    merchant_hint: str | None = None
    payment_method_hint: PaymentMethod | None = None
    external_ref: str = ""
    raw_row: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class ParsedStatementMetadata:
    """Account and summary metadata detected from a CSV or PDF statement."""

    institution: str | None = None
    statement_type: StatementType = StatementType.BANK
    account_subtype: str | None = None
    account_number_raw: str | None = None
    masked_number: str | None = None
    last_four_digits: str | None = None
    holder_name: str | None = None
    currency: str = "INR"
    statement_period_start: date | None = None
    statement_period_end: date | None = None
    opening_balance: Decimal | None = None
    closing_balance: Decimal | None = None
    total_debits: Decimal | None = None
    total_credits: Decimal | None = None
    due_date: date | None = None
    minimum_due: Decimal | None = None
    credit_limit: Decimal | None = None


@dataclass(slots=True)
class ParsedStatementResult:
    """Complete parsed CSV or PDF statement ready for account resolution and preview."""

    file_format: str  # "csv" or "pdf"
    file_hash: str
    parsed_by: str
    page_count: int | None
    is_password_protected: bool
    requires_password: bool = False
    invalid_password: bool = False
    error_message: str | None = None
    metadata: ParsedStatementMetadata = field(default_factory=ParsedStatementMetadata)
    lines: list[ParsedStatementLine] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    raw_text: str = ""


# ---------------------------------------------------------------------------
# Generic Value Parsers
# ---------------------------------------------------------------------------


def parse_statement_date(raw: str | None) -> date | None:
    """Parse common Indian and international statement date formats."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = re.sub(r"\s+", " ", raw.strip().replace(",", ""))
    cleaned = re.sub(r"\bSept\b", "Sep", cleaned, flags=re.I)
    for fmt in (
        "%d %b %Y",
        "%d %B %Y",
        "%d-%b-%Y",
        "%d-%B-%Y",
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%d.%m.%Y",
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%d-%m-%y",
        "%d/%m/%y",
        "%d.%m.%y",
        "%d %b %y",
        "%b %d %Y",
        "%B %d %Y",
        "%m/%d/%Y",
    ):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def parse_statement_decimal(
    raw: str | int | float | Decimal | None,
    *,
    allow_negative: bool = True,
) -> tuple[Decimal | None, str | None]:
    """Parse formatted currency value; returns ``(Decimal, optional Dr/Cr marker)``."""
    if raw is None:
        return None, None
    text = str(raw).strip()
    if not text or text in {"-", "--", "---", "NA", "N/A", "null", "None"}:
        return None, None

    marker: str | None = None
    marker_match = re.search(r"\b(CR|DR)\b\.?\s*$", text, re.I)
    if marker_match:
        marker = marker_match.group(1).lower()
        text = text[: marker_match.start()].strip()

    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()

    text = re.sub(r"^(?:rs\.?|inr|₹|\$|€|£)\s*", "", text, flags=re.I)
    text = text.replace(",", "").replace(" ", "")
    if not text:
        return None, marker

    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, marker

    if negative and dec > 0:
        dec = -dec
    if not allow_negative and dec < 0:
        dec = abs(dec)
    return dec.quantize(Decimal("0.01")), marker


def _extract_last_four(raw_acct: str | None) -> tuple[str | None, str | None]:
    """Return ``(masked_number, last_four_digits)`` from an account/card string."""
    if not raw_acct:
        return None, None
    digits = re.sub(r"\D", "", raw_acct)
    if len(digits) < 4:
        return None, None
    last4 = digits[-4:]
    return f"XX{last4}", last4


def _normalize_currency(raw: str | None) -> str:
    if not raw:
        return "INR"
    up = re.sub(r"\s+", " ", raw.strip().upper())
    if up in _CURRENCY_WORD_MAP:
        return _CURRENCY_WORD_MAP[up]
    if len(up) == 3 and up.isalpha():
        return up
    return "INR"


def _infer_payment_method_from_text(
    text: str,
    statement_type: StatementType,
) -> PaymentMethod | None:
    if statement_type == StatementType.CREDIT_CARD:
        return PaymentMethod.CREDIT_CARD
    low = text.lower()
    if re.search(r"\bupi\b|@[a-z]", low):
        return PaymentMethod.UPI
    if re.search(r"\b(?:neft|imps|rtgs|inft|fund\s+transfer)\b", low):
        return PaymentMethod.BANK_TRANSFER
    if re.search(r"\b(?:atw|atl|atm|ccwd|cash\s+withdrawal)\b", low):
        return PaymentMethod.CASH
    if re.search(r"\b(?:nach|ach|ecs|autopay)\b", low):
        return PaymentMethod.AUTO_DEBIT
    if re.search(r"\b(?:pos|pcd|vps|ips|debit\s+card)\b", low):
        return PaymentMethod.DEBIT_CARD
    if re.search(r"\b(?:netbank|bil|ib|os)\b", low):
        return PaymentMethod.NET_BANKING
    return None


def _build_line_external_ref(
    *,
    file_hash: str,
    row_index: int,
    occurred_at: date,
    amount: Decimal,
    direction: TransactionDirection,
    reference_number: str | None,
    description: str,
) -> str:
    """Create a stable idempotent external_ref per statement line across re-uploads."""
    if reference_number:
        clean_ref = re.sub(r"[^A-Za-z0-9_-]+", "", reference_number)[:40]
        if clean_ref:
            return f"stmt:{file_hash[:12]}:{row_index}:{clean_ref}"
    desc_digest = hashlib.sha256(
        f"{occurred_at.isoformat()}|{amount}|{direction.value}|{description}".encode()
    ).hexdigest()[:12]
    return f"stmt:{file_hash[:12]}:{row_index}:{desc_digest}"


def _extract_reference_from_text(text: str) -> str | None:
    match = _REF_TOKEN_RE.search(text)
    if match:
        return (match.group(1) or match.group(2) or "").strip() or None
    return None


def _extract_merchant_hint(description: str) -> str | None:
    """Extract clean short counterparty hint from structured bank narrations."""
    text = re.sub(r"\s+", " ", description).strip()
    if not text:
        return None
    # Kotak / standard UPI: UPI/NAME/BANK/REF/... or ICICI: Name \n UPI/Name/...
    upi_parts = [p.strip() for p in text.split("/") if p.strip()]
    if len(upi_parts) >= 3 and upi_parts[0].upper().endswith("UPI"):
        candidate = upi_parts[1]
        if candidate and not candidate.isdigit() and len(candidate) >= 2:
            return candidate[:80]
    # ICICI NEFT/IMPS/INF: INF/INFT/ref/acct/MECHLIN TECHNOLOGIES/Salary...
    if len(upi_parts) >= 5 and upi_parts[0].upper() in {"INF", "NEFT", "IMPS", "RTGS"}:
        # Pick the first descriptive alphabetic part after numeric IDs
        for part in upi_parts[2:]:
            if re.search(r"[A-Za-z]{3,}", part) and not part.upper().startswith(
                ("INFT", "DR", "CR")
            ):
                return part[:80]
    # IMPS received: Recd:IMPS/ref/NAME/BANK/...
    if text.upper().startswith("RECD:IMPS/") and len(upi_parts) >= 3:
        return upi_parts[2][:80]
    return None


# ---------------------------------------------------------------------------
# Generic Account & Statement Header Metadata Extractor
# ---------------------------------------------------------------------------


def extract_metadata_from_text(
    text: str,
    *,
    file_name: str = "",
) -> ParsedStatementMetadata:
    """Detect bank/card institution, account last-4, period, currency, and summary balances."""
    meta = ParsedStatementMetadata()
    sample = text[:12000]
    header_lines: list[str] = []
    for line in sample.splitlines():
        row_match = _ROW_START_RE.match(line)
        if row_match and parse_statement_date(row_match.group(2)):
            break
        header_lines.append(line)
    header = "\n".join(header_lines)
    issuer_context = "\n".join(
        line for line in text.splitlines() if _ISSUER_CONTEXT_RE.search(line)
    )

    # Identify the statement issuer from its header, not banks named in transaction narrations.
    for source in (issuer_context, header, file_name):
        if not source:
            continue
        ifsc_m = _IFSC_RE.search(source)
        if ifsc_m:
            meta.institution = _IFSC_INSTITUTION_MAP.get(ifsc_m.group(1)[:4].upper())
        if meta.institution:
            break
        brand_matches = [
            (match.start(), name)
            for pattern, name in _BRAND_PATTERNS
            if (match := pattern.search(source)) is not None
        ]
        if brand_matches:
            meta.institution = min(brand_matches, key=lambda match: match[0])[1]
            break

    # 2. Credit card vs Bank detection
    low_sample = sample.lower()
    if re.search(
        r"\b(?:credit\s+card\s+statement|card\s+statement|minimum\s+(?:amount\s+)?due|"
        r"total\s+credit\s+limit|available\s+credit\s+limit|payment\s+due\s+date)\b",
        low_sample,
    ):
        meta.statement_type = StatementType.CREDIT_CARD
        meta.account_subtype = "credit_card"
    else:
        meta.statement_type = StatementType.BANK
        sub_m = _ACCT_SUBTYPE_RE.search(sample)
        if sub_m:
            sub_val = sub_m.group(1).lower()
            meta.account_subtype = "savings" if "saving" in sub_val else sub_val

    # 3. Account / Card number & last 4
    for acct_pat in _ACCOUNT_NO_PATTERNS:
        m = acct_pat.search(sample)
        if m:
            raw_num = m.group(1).strip()
            masked, last4 = _extract_last_four(raw_num)
            if last4:
                meta.account_number_raw = raw_num
                meta.masked_number = masked
                meta.last_four_digits = last4
                break

    # 4. Currency
    cur_m = re.search(
        r"\b(?:currency|in)\s*[:\s-]*(INDIAN\s+RUPEES?|INR|USD|EUR|GBP|SGD|AED)\b",
        sample,
        re.I,
    )
    if cur_m:
        meta.currency = _normalize_currency(cur_m.group(1))

    # 5. Customer / Holder Name
    holder_m = _HOLDER_NAME_RE.search(sample)
    if holder_m:
        cand = holder_m.group(1).strip()
        if len(cand) >= 3 and not re.search(r"\b(?:account|statement|branch)\b", cand, re.I):
            meta.holder_name = cand

    # 6. Period dates
    for p_pat in _PERIOD_RANGE_PATTERNS:
        pm = p_pat.search(sample)
        if pm:
            start_d = parse_statement_date(pm.group(1))
            end_d = parse_statement_date(pm.group(2))
            if start_d and end_d and end_d >= start_d:
                meta.statement_period_start = start_d
                meta.statement_period_end = end_d
                break

    # 7. Opening / Closing balances & Card Due fields (search full text for page-5 summaries)
    open_m = _OPENING_BAL_RE.search(text)
    if open_m:
        val, marker = parse_statement_decimal(
            f"{open_m.group(1)} {open_m.group(2) or ''}",
            allow_negative=True,
        )
        if val is not None:
            meta.opening_balance = -abs(val) if marker == "dr" else val

    close_m = _CLOSING_BAL_RE.search(text)
    if close_m:
        val, marker = parse_statement_decimal(
            f"{close_m.group(1)} {close_m.group(2) or ''}",
            allow_negative=True,
        )
        if val is not None:
            meta.closing_balance = -abs(val) if marker == "dr" else val

    # Kotak style Account Summary pair: "Savings Account (SA): 1,332.58 9,025.78"
    pair_m = _SUMMARY_PAIR_RE.search(text)
    if pair_m:
        op_val, _ = parse_statement_decimal(pair_m.group(1), allow_negative=True)
        cl_val, _ = parse_statement_decimal(pair_m.group(2), allow_negative=True)
        if meta.opening_balance is None and op_val is not None:
            meta.opening_balance = op_val
        if meta.closing_balance is None and cl_val is not None:
            meta.closing_balance = cl_val

    min_m = _MIN_DUE_RE.search(text)
    if min_m:
        meta.minimum_due, _ = parse_statement_decimal(min_m.group(1), allow_negative=False)

    due_m = _DUE_DATE_RE.search(text)
    if due_m:
        meta.due_date = parse_statement_date(due_m.group(1))

    lim_m = _CREDIT_LIMIT_RE.search(text)
    if lim_m:
        meta.credit_limit, _ = parse_statement_decimal(lim_m.group(1), allow_negative=False)

    return meta


# ---------------------------------------------------------------------------
# Generic CSV Parser
# ---------------------------------------------------------------------------

_CSV_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "date": (
        "transaction date",
        "txn date",
        "trans date",
        "value date",
        "posting date",
        "date",
    ),
    "description": (
        "transaction remarks",
        "description",
        "narration",
        "particulars",
        "details",
        "merchant",
        "remarks",
    ),
    "ref": (
        "chq/ref. no.",
        "chq./ref.no.",
        "chq/ref no",
        "cheque number",
        "cheque no",
        "ref no",
        "reference",
        "utr",
        "txn id",
        "external_ref",
    ),
    "debit": (
        "withdrawal (dr.)",
        "withdrawal amount (inr)",
        "withdrawal amt",
        "withdrawal",
        "debit amount",
        "debit",
        "dr",
    ),
    "credit": (
        "deposit (cr.)",
        "deposit amount (inr)",
        "deposit amt",
        "deposit",
        "credit amount",
        "credit",
        "cr",
    ),
    "amount": ("amount", "transaction amount", "txn amount"),
    "direction": ("dr/cr", "type", "direction", "cr/dr", "dr / cr"),
    "balance": (
        "balance",
        "balance (inr)",
        "closing balance",
        "running balance",
        "available balance",
    ),
}


def _match_csv_column(header_cell: str) -> str | None:
    norm = re.sub(r"\s+", " ", header_cell.strip().lower().replace("_", " "))
    for canonical, aliases in _CSV_HEADER_ALIASES.items():
        if norm in aliases:
            return canonical
    # Substring fallback for bank-specific variations like "Withdrawal Amt (INR)"
    if "date" in norm and ("txn" in norm or "trans" in norm or "value" in norm or norm == "date"):
        return "date"
    if any(k in norm for k in ("remark", "narrat", "particular", "descript")):
        return "description"
    if any(k in norm for k in ("withdraw", "debit")) and "date" not in norm:
        return "debit"
    if any(k in norm for k in ("deposit", "credit")) and "card" not in norm and "limit" not in norm:
        return "credit"
    if "balance" in norm:
        return "balance"
    if any(k in norm for k in ("chq", "cheque", "ref", "utr")):
        return "ref"
    if "amount" in norm:
        return "amount"
    return None


def parse_csv_statement(
    file_bytes: bytes,
    *,
    file_name: str,
) -> ParsedStatementResult:
    """Parse any bank or credit card CSV statement with pre-header metadata detection."""
    file_hash = hashlib.sha256(file_bytes).hexdigest()
    decoded = ""
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            decoded = file_bytes.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not decoded.strip():
        raise DomainValidationError("Uploaded CSV statement file is empty.")

    sample = decoded[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel

    rows = list(csv.reader(io.StringIO(decoded), dialect=dialect))
    header_idx: int | None = None
    col_map: dict[int, str] = {}

    for idx, row in enumerate(rows[:60]):
        if len([c for c in row if c.strip()]) < 3:
            continue
        mapped: dict[int, str] = {}
        for col_i, cell in enumerate(row):
            canonical = _match_csv_column(cell)
            if canonical and canonical not in mapped.values():
                mapped[col_i] = canonical
        has_date = "date" in mapped.values()
        has_money = any(k in mapped.values() for k in ("debit", "credit", "amount"))
        if has_date and has_money:
            header_idx = idx
            col_map = mapped
            break

    if header_idx is None:
        raise DomainValidationError(
            "Could not locate a valid CSV transaction header row "
            "(need Date and Debit/Credit or Amount columns)."
        )

    raw_lines = decoded.splitlines()
    banner_raw = "\n".join(raw_lines[:header_idx])
    banner_joined = "\n".join(" ".join(c for c in r if c.strip()) for r in rows[:header_idx])
    footer_joined = "\n".join(
        " ".join(c for c in r if c.strip()) for r in rows[header_idx + 1 :][-15:]
    )
    meta = extract_metadata_from_text(
        f"{banner_raw}\n{banner_joined}\n{footer_joined}",
        file_name=file_name,
    )

    inv_col = {v: k for k, v in col_map.items()}
    parsed_lines: list[ParsedStatementLine] = []
    warnings: list[str] = []
    total_debits = Decimal("0.00")
    total_credits = Decimal("0.00")

    for _raw_idx, row in enumerate(rows[header_idx + 1 :], start=1):
        if not any(cell.strip() for cell in row):
            continue

        def _cell(key: str, _row: list[str] = row) -> str:
            idx = inv_col.get(key)
            return _row[idx].strip() if idx is not None and idx < len(_row) else ""

        date_str = _cell("date")
        desc_str = _cell("description") or "Statement transaction"
        bal_str = _cell("balance")

        # Handle dedicated "Opening Balance" / "Closing Balance" summary rows inside table
        if re.search(r"opening\s+balance", f"{date_str} {desc_str}", re.I):
            op_val, _ = parse_statement_decimal(bal_str or _cell("amount"), allow_negative=True)
            if op_val is not None and meta.opening_balance is None:
                meta.opening_balance = op_val
            continue
        if re.search(r"closing\s+balance", f"{date_str} {desc_str}", re.I):
            cl_val, _ = parse_statement_decimal(bal_str or _cell("amount"), allow_negative=True)
            if cl_val is not None and meta.closing_balance is None:
                meta.closing_balance = cl_val
            continue

        parsed_date = parse_statement_date(date_str)
        if parsed_date is None:
            continue

        debit_val, _ = parse_statement_decimal(_cell("debit"), allow_negative=False)
        credit_val, _ = parse_statement_decimal(_cell("credit"), allow_negative=False)
        amt_val, amt_marker = parse_statement_decimal(_cell("amount"), allow_negative=True)
        bal_val, _ = parse_statement_decimal(bal_str, allow_negative=True)
        dir_hint = _cell("direction").lower()

        amount: Decimal | None = None
        direction: TransactionDirection | None = None

        if debit_val is not None and debit_val > 0 and (credit_val is None or credit_val == 0):
            amount = debit_val
            direction = TransactionDirection.DEBIT
        elif credit_val is not None and credit_val > 0 and (debit_val is None or debit_val == 0):
            amount = credit_val
            direction = TransactionDirection.CREDIT
        elif amt_val is not None and amt_val != 0:
            amount = abs(amt_val)
            if amt_marker == "cr" or dir_hint in {"cr", "credit", "deposit", "c"}:
                direction = TransactionDirection.CREDIT
            elif amt_marker == "dr" or dir_hint in {"dr", "debit", "withdrawal", "d"}:
                direction = TransactionDirection.DEBIT
            elif amt_val < 0:
                direction = TransactionDirection.DEBIT
            elif meta.statement_type == StatementType.CREDIT_CARD:
                direction = TransactionDirection.DEBIT
            else:
                direction = TransactionDirection.DEBIT

        if amount is None or direction is None or amount <= 0:
            continue

        ref = _cell("ref") or _extract_reference_from_text(desc_str)
        merchant_hint = _extract_merchant_hint(desc_str)
        pm_hint = _infer_payment_method_from_text(desc_str, meta.statement_type)
        ext_ref = _build_line_external_ref(
            file_hash=file_hash,
            row_index=len(parsed_lines) + 1,
            occurred_at=parsed_date,
            amount=amount,
            direction=direction,
            reference_number=ref,
            description=desc_str,
        )
        raw_dict = {
            rows[header_idx][c_i].strip(): row[c_i].strip()
            for c_i in range(min(len(rows[header_idx]), len(row)))
        }

        parsed_lines.append(
            ParsedStatementLine(
                row_index=len(parsed_lines) + 1,
                occurred_at=parsed_date,
                description=desc_str,
                amount=amount,
                direction=direction,
                balance=bal_val,
                reference_number=ref,
                merchant_hint=merchant_hint,
                payment_method_hint=pm_hint,
                external_ref=ext_ref,
                raw_row=raw_dict,
            )
        )
        if direction == TransactionDirection.DEBIT:
            total_debits += amount
        else:
            total_credits += amount

    if not parsed_lines:
        raise DomainValidationError("No transaction rows could be parsed from the uploaded CSV.")

    _finalize_parsed_metadata(meta, parsed_lines, total_debits, total_credits)
    return ParsedStatementResult(
        file_format="csv",
        file_hash=file_hash,
        parsed_by="deterministic_csv",
        page_count=None,
        is_password_protected=False,
        metadata=meta,
        lines=parsed_lines,
        warnings=warnings,
        raw_text=decoded[:40000],
    )


# ---------------------------------------------------------------------------
# Generic PDF Parser (Layout Columns + Running Balance Math + Groq Fallback)
# ---------------------------------------------------------------------------


def _detect_layout_column_ranges(
    layout_lines: list[str],
) -> tuple[int | None, int | None, int | None]:
    """Detect character x-offsets for Withdrawal(Dr), Deposit(Cr), and Balance columns."""
    for idx, line in enumerate(layout_lines[:80]):
        window = " ".join(layout_lines[idx : idx + 3])
        if _TABLE_HEADER_RE.search(line) or _TABLE_HEADER_RE.search(window):
            # Search each line in the small header window for column offsets
            w_idx = -1
            d_idx = -1
            b_idx = -1
            for h_ln in layout_lines[max(0, idx - 1) : idx + 3]:
                low = h_ln.lower()
                for kw in ("withdrawal", "debit"):
                    pos = low.find(kw)
                    if pos >= 0:
                        w_idx = max(w_idx, pos)
                for kw in ("deposit", "credit"):
                    pos = low.find(kw)
                    if pos >= 0 and "credit card" not in low[max(0, pos - 6) : pos + 12]:
                        d_idx = max(d_idx, pos)
                pos_b = low.find("balance")
                if pos_b >= 0:
                    b_idx = max(b_idx, pos_b)
            if w_idx >= 0 and d_idx > w_idx:
                return w_idx, d_idx, b_idx if b_idx > d_idx else None
    return None, None, None


def _parse_amount_and_balance_from_block(
    block_text: str,
    layout_block: str | None,
    *,
    col_bounds: tuple[int | None, int | None, int | None],
    prev_balance: Decimal | None,
    statement_type: StatementType,
) -> tuple[Decimal | None, TransactionDirection | None, Decimal | None, str, int | None]:
    """Extract amount, direction, balance, clean description, and amount right x-offset."""
    # Gather layout x-positions (end offset since monetary columns are right-aligned)
    token_positions: list[tuple[Decimal, str | None, int | None]] = []
    search_source = (
        layout_block
        if layout_block and _AMOUNT_TOKEN_RE.search(layout_block)
        else block_text
    )
    for line in search_source.splitlines():
        for m in _AMOUNT_TOKEN_RE.finditer(line):
            val, marker = parse_statement_decimal(m.group(0), allow_negative=True)
            if val is not None:
                token_positions.append((val, marker, m.end() if layout_block else None))

    if not token_positions:
        return None, None, None, block_text, None

    # Clean description by removing trailing balance/amount/marker tokens
    clean_desc = block_text
    w_col, d_col, b_col = col_bounds

    # Case A: Bank statement with running Balance column -> last token is Balance,
    # second-to-last is Txn Amount.
    row_balance: Decimal | None = None
    txn_amount: Decimal | None = None
    txn_marker: str | None = None
    txn_x: int | None = None

    if len(token_positions) >= 2:
        row_balance, _, _ = token_positions[-1]
        raw_amt, txn_marker, txn_x = token_positions[-2]
        txn_amount = abs(raw_amt)
    elif len(token_positions) == 1:
        # Credit card statement without running balance column
        raw_amt, txn_marker, txn_x = token_positions[0]
        txn_amount = abs(raw_amt)

    if txn_amount is None or txn_amount <= 0:
        return None, None, None, block_text, None

    # Cut trailing amount + optional balance from lines that hold amounts
    block_lines = block_text.splitlines()
    amount_line_indexes = [
        idx for idx, line in enumerate(block_lines) if _AMOUNT_TOKEN_RE.search(line)
    ]
    # PDF text objects are sometimes emitted in visual-column order rather than
    # reading order. In that case a page header or cardholder address can follow
    # the final transaction amount in extracted text and get appended to that row.
    # A transaction narration may wrap before the amount, but text after the final
    # amount line belongs to the next page region, not this transaction.
    last_amount_line = max(amount_line_indexes) if amount_line_indexes else len(block_lines) - 1

    trimmed_lines: list[str] = []
    amt_str = f"{txn_amount:,.2f}"
    bal_str = f"{row_balance:,.2f}" if row_balance is not None else None
    for idx, ln in enumerate(block_lines):
        if idx > last_amount_line:
            break
        s = re.sub(
            r"\s+(?:-?\d{1,3}(?:,\d{2,3})*\.\d{2}|-?\d+\.\d{2})(?:\s*(?:Cr|Dr))?"
            r"(?:\s+(?:-?\d{1,3}(?:,\d{2,3})*\.\d{2}|-?\d+\.\d{2})(?:\s*(?:Cr|Dr))?)?\s*$",
            "",
            ln,
            flags=re.I,
        ).strip()
        if s and s not in {amt_str, bal_str}:
            trimmed_lines.append(s)
    clean_desc = re.sub(r"\s+", " ", " ".join(trimmed_lines)).strip() or block_text.strip()

    # Determine Debit vs Credit reliably:
    direction: TransactionDirection | None = None

    # 1. Explicit Dr/Cr marker on amount (very common on Credit Card statements: "1,250.00 Cr")
    if txn_marker == "cr":
        direction = TransactionDirection.CREDIT
    elif txn_marker == "dr":
        direction = TransactionDirection.DEBIT

    # 2. Mathematical running-balance verification (100% deterministic for Bank statements!)
    if direction is None and prev_balance is not None and row_balance is not None:
        is_debit = abs((prev_balance - txn_amount) - row_balance) <= Decimal("0.02")
        is_credit = abs((prev_balance + txn_amount) - row_balance) <= Decimal("0.02")
        if is_debit and not is_credit:
            direction = TransactionDirection.DEBIT
        elif is_credit and not is_debit:
            direction = TransactionDirection.CREDIT

    # 3. Layout x-offset column fallback (used for Row 1 when Opening Balance wasn't printed).
    if direction is None and txn_x is not None and w_col is not None and d_col is not None:
        midpoint = (w_col + d_col + 12) / 2.0
        if b_col is not None and abs(txn_x - b_col) < 8 and txn_x >= d_col:
            direction = TransactionDirection.CREDIT
        elif txn_x >= midpoint:
            direction = TransactionDirection.CREDIT
        else:
            direction = TransactionDirection.DEBIT

    # 4. Textual credit keywords fallback (Credit card payments/cashback/interest)
    if direction is None:
        low_desc = clean_desc.lower()
        if statement_type == StatementType.CREDIT_CARD:
            if re.search(
                r"\b(?:payment\s+received|thank\s+you|bbps|neft\s+payment|cashback|refund|reversal)\b",
                low_desc,
            ):
                direction = TransactionDirection.CREDIT
            else:
                direction = TransactionDirection.DEBIT
        elif re.search(
            r"\b(?:recd:|credited|int\.?pd|interest\s+paid|neftinw|salary|refund)\b", low_desc
        ):
            direction = TransactionDirection.CREDIT
        else:
            direction = TransactionDirection.DEBIT

    return txn_amount, direction, row_balance, clean_desc, txn_x


def _parse_pdf_rows_deterministic(
    plain_pages: list[str],
    layout_pages: list[str],
    *,
    file_hash: str,
    meta: ParsedStatementMetadata,
) -> list[ParsedStatementLine]:
    """Parse multi-page PDF transaction tables using row grouping + running balance check."""
    plain_lines_all = [ln for p in plain_pages for ln in p.splitlines()]
    layout_lines_all = [ln for p in layout_pages for ln in p.splitlines()]
    col_bounds = _detect_layout_column_ranges(layout_lines_all)

    # Filter out repeating headers/footers and stop at End of Statement / Legends
    filtered_plain: list[str] = []
    for raw_ln in plain_lines_all:
        stripped = raw_ln.strip()
        if not stripped:
            continue
        if _PDF_STOP_SECTION_RE.match(stripped):
            break
        if _PDF_NOISE_LINE_RE.match(stripped) or _TABLE_HEADER_RE.search(stripped):
            continue
        # Skip repeating Kotak top page headers mid-table
        if meta.holder_name and stripped.lower() == meta.holder_name.lower():
            continue
        if meta.account_number_raw and stripped.startswith("Account No."):
            continue
        if re.match(r"^(?:Savings|Current)\s+Account\s+Transactions$", stripped, re.I):
            continue
        filtered_plain.append(raw_ln)

    # Index layout lines for quick spatial lookup by matching line prefix
    layout_lookup: dict[str, list[str]] = {}
    for l_ln in layout_lines_all:
        key = re.sub(r"\s+", " ", l_ln.strip())[:48]
        if key:
            layout_lookup.setdefault(key, []).append(l_ln)

    # Group lines into row blocks starting on `<optional SNo> <Date> ...`
    raw_blocks: list[tuple[date, str]] = []
    opening_seen: Decimal | None = meta.opening_balance
    curr_date: date | None = None
    curr_lines: list[str] = []

    for ln in filtered_plain:
        stripped = ln.strip()
        open_row_m = _OPENING_ROW_RE.match(stripped)
        if open_row_m:
            val, _ = parse_statement_decimal(open_row_m.group(1), allow_negative=True)
            if val is not None:
                opening_seen = val
                if meta.opening_balance is None:
                    meta.opening_balance = val
            continue

        row_m = _ROW_START_RE.match(stripped)
        if row_m:
            cand_date = parse_statement_date(row_m.group(2))
            if cand_date is not None:
                if curr_date is not None and curr_lines:
                    raw_blocks.append((curr_date, "\n".join(curr_lines)))
                curr_date = cand_date
                remainder = (row_m.group(3) or "").strip()
                curr_lines = [remainder] if remainder else []
                continue

        if curr_date is not None:
            curr_lines.append(stripped)

    if curr_date is not None and curr_lines:
        raw_blocks.append((curr_date, "\n".join(curr_lines)))

    parsed_lines: list[ParsedStatementLine] = []
    prev_balance: Decimal | None = opening_seen
    debit_xs: list[int] = []
    credit_xs: list[int] = []
    row_xs: list[int | None] = []

    for _idx, (row_date, block_text) in enumerate(raw_blocks, start=1):
        # Match corresponding layout lines when available
        matched_layout_lines: list[str] = []
        for sub in block_text.splitlines():
            key = re.sub(r"\s+", " ", sub.strip())[:48]
            candidates = layout_lookup.get(key)
            if candidates:
                matched_layout_lines.append(candidates.pop(0))
        layout_block = "\n".join(matched_layout_lines) if matched_layout_lines else None

        had_prev_bal = prev_balance is not None
        amount, direction, row_balance, clean_desc, txn_x = _parse_amount_and_balance_from_block(
            block_text,
            layout_block,
            col_bounds=col_bounds,
            prev_balance=prev_balance,
            statement_type=meta.statement_type,
        )
        if amount is None or direction is None:
            continue

        if had_prev_bal and row_balance is not None and txn_x is not None:
            if direction == TransactionDirection.DEBIT:
                debit_xs.append(txn_x)
            else:
                credit_xs.append(txn_x)

        # Extract Ref/Chq token separately from description
        ref = _extract_reference_from_text(clean_desc)
        if ref:
            clean_desc_no_dup_ref = (
                clean_desc.replace(ref, "").strip() if clean_desc.endswith(ref) else clean_desc
            )
        else:
            clean_desc_no_dup_ref = clean_desc

        merchant_hint = _extract_merchant_hint(clean_desc_no_dup_ref)
        pm_hint = _infer_payment_method_from_text(clean_desc_no_dup_ref, meta.statement_type)
        ext_ref = _build_line_external_ref(
            file_hash=file_hash,
            row_index=len(parsed_lines) + 1,
            occurred_at=row_date,
            amount=amount,
            direction=direction,
            reference_number=ref,
            description=clean_desc_no_dup_ref,
        )
        parsed_lines.append(
            ParsedStatementLine(
                row_index=len(parsed_lines) + 1,
                occurred_at=row_date,
                description=clean_desc_no_dup_ref,
                amount=amount,
                direction=direction,
                balance=row_balance,
                reference_number=ref,
                merchant_hint=merchant_hint,
                payment_method_hint=pm_hint,
                external_ref=ext_ref,
            )
        )
        row_xs.append(txn_x)
        if row_balance is not None:
            prev_balance = row_balance

    # Refine Row 1 direction using verified Debit/Credit column x-offsets if Opening omitted.
    if parsed_lines and opening_seen is None and row_xs[0] is not None and debit_xs and credit_xs:
        avg_debit_x = sum(debit_xs) / len(debit_xs)
        avg_credit_x = sum(credit_xs) / len(credit_xs)
        row1_x = row_xs[0]
        if row1_x is not None and abs(avg_credit_x - avg_debit_x) >= 4:
            inferred_dir = (
                TransactionDirection.CREDIT
                if abs(row1_x - avg_credit_x) < abs(row1_x - avg_debit_x)
                else TransactionDirection.DEBIT
            )
            if parsed_lines[0].direction != inferred_dir:
                parsed_lines[0].direction = inferred_dir
                parsed_lines[0].external_ref = _build_line_external_ref(
                    file_hash=file_hash,
                    row_index=1,
                    occurred_at=parsed_lines[0].occurred_at,
                    amount=parsed_lines[0].amount,
                    direction=inferred_dir,
                    reference_number=parsed_lines[0].reference_number,
                    description=parsed_lines[0].description,
                )

    # Derive opening/closing balances from verified running chain if missing from header
    if parsed_lines and meta.statement_type == StatementType.BANK:
        first = parsed_lines[0]
        if meta.opening_balance is None and first.balance is not None:
            if first.direction == TransactionDirection.DEBIT:
                meta.opening_balance = first.balance + first.amount
            else:
                meta.opening_balance = first.balance - first.amount
        last = parsed_lines[-1]
        if meta.closing_balance is None and last.balance is not None:
            meta.closing_balance = last.balance

    return parsed_lines


async def _parse_pdf_rows_llm_fallback(
    plain_pages: list[str],
    *,
    llm_client: GroqLLMClient,
    file_hash: str,
    meta: ParsedStatementMetadata,
) -> list[ParsedStatementLine]:
    """Chunked Groq JSON extraction fallback for uncommon PDF statement layouts."""
    if not llm_client.is_configured:
        return []

    parsed_lines: list[ParsedStatementLine] = []
    system_prompt = (
        "You extract transactions and header summary from a bank or credit card statement page. "
        "Return JSON with optional keys: 'institution', 'account_last_four', 'statement_type' "
        "('bank' or 'credit_card'), 'opening_balance', 'closing_balance', and 'transactions' "
        "(list of objects with keys: 'date' (YYYY-MM-DD), 'description', "
        "'amount' (positive number), 'direction' ('debit' or 'credit'), "
        "'reference_number' (string or null), 'balance' (number or null)). "
        "Ignore legends, footer disclaimers, and page headers."
    )
    for page_text in plain_pages[:12]:
        trimmed = page_text.strip()
        if len(trimmed) < 30 or _PDF_STOP_SECTION_RE.match(trimmed):
            continue
        try:
            raw = await llm_client.complete_json(
                system_prompt=system_prompt,
                user_prompt=trimmed[:9000],
            )
        except ExternalServiceError:
            continue

        if not meta.institution and isinstance(raw.get("institution"), str):
            meta.institution = raw["institution"].strip()[:120]
        if not meta.last_four_digits and isinstance(raw.get("account_last_four"), str):
            digits = re.sub(r"\D", "", raw["account_last_four"])
            if len(digits) == 4:
                meta.last_four_digits = digits
                meta.masked_number = f"XX{digits}"

        raw_txs: Any = raw.get("transactions")
        if not isinstance(raw_txs, list):
            continue
        for item in raw_txs:
            if not isinstance(item, dict):
                continue
            dt = parse_statement_date(str(item.get("date") or ""))
            amt, _ = parse_statement_decimal(item.get("amount"), allow_negative=False)
            dir_str = str(item.get("direction") or "").lower()
            if dt is None or amt is None or amt <= 0 or dir_str not in {"debit", "credit"}:
                continue
            direction = (
                TransactionDirection.CREDIT if dir_str == "credit" else TransactionDirection.DEBIT
            )
            desc = str(item.get("description") or "Statement transaction").strip()[:500]
            ref_raw = item.get("reference_number")
            ref = ref_raw.strip()[:64] if isinstance(ref_raw, str) and ref_raw.strip() else None
            bal, _ = parse_statement_decimal(item.get("balance"), allow_negative=True)
            row_idx = len(parsed_lines) + 1
            parsed_lines.append(
                ParsedStatementLine(
                    row_index=row_idx,
                    occurred_at=dt,
                    description=desc,
                    amount=amt,
                    direction=direction,
                    balance=bal,
                    reference_number=ref,
                    merchant_hint=_extract_merchant_hint(desc),
                    payment_method_hint=_infer_payment_method_from_text(desc, meta.statement_type),
                    external_ref=_build_line_external_ref(
                        file_hash=file_hash,
                        row_index=row_idx,
                        occurred_at=dt,
                        amount=amt,
                        direction=direction,
                        reference_number=ref,
                        description=desc,
                    ),
                )
            )
    return parsed_lines


def _finalize_parsed_metadata(
    meta: ParsedStatementMetadata,
    lines: list[ParsedStatementLine],
    total_debits: Decimal,
    total_credits: Decimal,
) -> None:
    meta.total_debits = total_debits.quantize(Decimal("0.01"))
    meta.total_credits = total_credits.quantize(Decimal("0.01"))
    if lines:
        dates = [line.occurred_at for line in lines]
        if meta.statement_period_start is None:
            meta.statement_period_start = min(dates)
        if meta.statement_period_end is None:
            meta.statement_period_end = max(dates)
        if meta.statement_type == StatementType.BANK:
            earliest, latest = (
                (lines[-1], lines[0])
                if lines[0].occurred_at > lines[-1].occurred_at
                else (lines[0], lines[-1])
            )
            if meta.opening_balance is None and earliest.balance is not None:
                meta.opening_balance = (
                    earliest.balance + earliest.amount
                    if earliest.direction == TransactionDirection.DEBIT
                    else earliest.balance - earliest.amount
                )
            if meta.closing_balance is None and latest.balance is not None:
                meta.closing_balance = latest.balance


def _compute_line_totals(lines: list[ParsedStatementLine]) -> tuple[Decimal, Decimal]:
    debits = sum(
        (ln.amount for ln in lines if ln.direction == TransactionDirection.DEBIT),
        Decimal("0.00"),
    )
    credits = sum(
        (ln.amount for ln in lines if ln.direction == TransactionDirection.CREDIT),
        Decimal("0.00"),
    )
    return debits.quantize(Decimal("0.01")), credits.quantize(Decimal("0.01"))


async def parse_pdf_statement(
    pdf_bytes: bytes,
    *,
    file_name: str,
    password: str | None = None,
    use_llm: bool = True,
    llm_client: GroqLLMClient | None = None,
) -> ParsedStatementResult:
    """Parse any bank or credit card PDF statement, prompting cleanly when password-locked."""
    if not pdf_bytes:
        raise DomainValidationError("Uploaded PDF statement cannot be empty.")

    file_hash = hashlib.sha256(pdf_bytes).hexdigest()
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes), strict=False)
    except PdfReadError as exc:
        raise DomainValidationError(f"Invalid or corrupted PDF file: {exc}") from exc

    is_encrypted = reader.is_encrypted
    if is_encrypted:
        if not password:
            return ParsedStatementResult(
                file_format="pdf",
                file_hash=file_hash,
                parsed_by="password_required",
                page_count=None,
                is_password_protected=True,
                requires_password=True,
                invalid_password=False,
                error_message=(
                    "This PDF is password-protected. Enter the PDF password to unlock and parse."
                ),
            )
        try:
            decrypt_status = reader.decrypt(password)
        except Exception as exc:
            return ParsedStatementResult(
                file_format="pdf",
                file_hash=file_hash,
                parsed_by="password_required",
                page_count=None,
                is_password_protected=True,
                requires_password=True,
                invalid_password=True,
                error_message=f"Could not decrypt PDF with the provided password ({exc}).",
            )
        if decrypt_status == 0:
            return ParsedStatementResult(
                file_format="pdf",
                file_hash=file_hash,
                parsed_by="password_required",
                page_count=None,
                is_password_protected=True,
                requires_password=True,
                invalid_password=True,
                error_message="Incorrect PDF password. Please verify and try again.",
            )

    page_count = len(reader.pages)
    if page_count == 0:
        raise DomainValidationError("Uploaded PDF contains zero pages.")

    plain_pages: list[str] = []
    layout_pages: list[str] = []
    for page in reader.pages:
        plain = (page.extract_text() or "").strip()
        try:
            layout = (page.extract_text(extraction_mode="layout") or "").strip()
        except Exception:
            layout = plain
        if plain:
            plain_pages.append(plain)
        if layout:
            layout_pages.append(layout)

    full_text = "\n\n".join(plain_pages).strip()
    if not full_text:
        raise DomainValidationError(
            "No selectable text found in this PDF (scanned image-only PDFs require OCR)."
        )

    meta = extract_metadata_from_text(full_text, file_name=file_name)
    parsed_lines = _parse_pdf_rows_deterministic(
        plain_pages,
        layout_pages,
        file_hash=file_hash,
        meta=meta,
    )
    parsed_by = "deterministic_pdf"
    warnings: list[str] = []

    total_debits, total_credits = _compute_line_totals(parsed_lines)

    # Check if opening+credits-debits != closing OR 0 rows -> offer Groq AI extraction fallback
    balance_mismatch = False
    if (
        parsed_lines
        and meta.statement_type == StatementType.BANK
        and meta.opening_balance is not None
        and meta.closing_balance is not None
    ):
        computed_close = meta.opening_balance + total_credits - total_debits
        if abs(computed_close - meta.closing_balance) > Decimal("0.05"):
            balance_mismatch = True

    if (not parsed_lines or balance_mismatch) and use_llm:
        client = llm_client or GroqLLMClient()
        llm_lines = await _parse_pdf_rows_llm_fallback(
            plain_pages,
            llm_client=client,
            file_hash=file_hash,
            meta=meta,
        )
        if llm_lines:
            llm_deb, llm_cred = _compute_line_totals(llm_lines)
            use_llm_result = not parsed_lines
            if (
                balance_mismatch
                and meta.opening_balance is not None
                and meta.closing_balance is not None
            ):
                det_diff = abs(
                    (meta.opening_balance + total_credits - total_debits) - meta.closing_balance
                )
                llm_diff = abs((meta.opening_balance + llm_cred - llm_deb) - meta.closing_balance)
                if llm_diff < det_diff:
                    use_llm_result = True
            if use_llm_result:
                parsed_lines = llm_lines
                total_debits, total_credits = llm_deb, llm_cred
                parsed_by = "groq_pdf_fallback"

    if not parsed_lines:
        warnings.append(
            "Statement metadata was read, but no tabular rows were detected automatically."
        )

    _finalize_parsed_metadata(meta, parsed_lines, total_debits, total_credits)
    return ParsedStatementResult(
        file_format="pdf",
        file_hash=file_hash,
        parsed_by=parsed_by,
        page_count=page_count,
        is_password_protected=is_encrypted,
        metadata=meta,
        lines=parsed_lines,
        warnings=warnings,
        raw_text=full_text,
    )


async def parse_statement_file(
    file_bytes: bytes,
    *,
    file_name: str,
    password: str | None = None,
    use_llm: bool = True,
    llm_client: GroqLLMClient | None = None,
) -> ParsedStatementResult:
    """Dispatch uploaded CSV or PDF statement bytes to the appropriate parser."""
    lower = file_name.strip().lower()
    if lower.endswith(".pdf") or file_bytes.lstrip()[:5] == b"%PDF-":
        return await parse_pdf_statement(
            file_bytes,
            file_name=file_name,
            password=password,
            use_llm=use_llm,
            llm_client=llm_client,
        )
    if lower.endswith((".csv", ".txt")):
        return parse_csv_statement(file_bytes, file_name=file_name)
    raise DomainValidationError(
        "Unsupported statement format. Only PDF (.pdf) and CSV (.csv) files are supported."
    )
