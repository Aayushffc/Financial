"""Deterministic financial email classification service."""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.raw_financial_record import (
    EmailClassification,
    RawFinancialRecord,
    RecordProcessingStatus,
)
from app.repositories import RawFinancialRecordRepository

_AMOUNT_RE = re.compile(r"(?:rs\.?|inr|₹)\s*[\d,]+(?:\.\d{1,2})?", re.IGNORECASE)
_OTP_RE = re.compile(
    r"\b(?:otp|one[- ]time password|verification code|2fa|login alert|new sign[- ]?in)\b",
    re.IGNORECASE,
)
_TRANSACTION_VERB_RE = re.compile(
    r"\b(?:debited|credited|spent|paid|charged|withdrawn|deposited|received|transferred|refunded)\b",
    re.IGNORECASE,
)
_STATEMENT_RE = re.compile(
    r"\b(?:e-?statement|credit card statement|account statement"
    r"|monthly statement|billing statement)\b",
    re.IGNORECASE,
)
_BILL_DUE_RE = re.compile(
    r"\b(?:total amount due|minimum amount due|bill is generated"
    r"|payment due|bill due|due date|autopay reminder)\b",
    re.IGNORECASE,
)
_SALARY_RE = re.compile(
    r"\b(?:salary credited|monthly salary|payroll credited|salary for)\b",
    re.IGNORECASE,
)
_REFUND_RE = re.compile(
    r"\b(?:refund(?:ed)?|credited back|reversal|cashback credited|amount reversed)\b",
    re.IGNORECASE,
)
_CARD_RE = re.compile(
    r"\b(?:credit card|card ending|cc ending|credit card xx|spent on your .* card)\b",
    re.IGNORECASE,
)
_UPI_RE = re.compile(
    r"\b(?:upi|vpa|bhim|gpay|google pay|phonepe|paytm|upi ref)\b",
    re.IGNORECASE,
)
_BANK_RE = re.compile(
    r"\b(?:a/c|acct|account|savings|imps|neft|rtgs|avl bal|available balance)\b",
    re.IGNORECASE,
)
_ORDER_RE = re.compile(
    r"\b(?:order confirmed|order placed|tax invoice|payment receipt|your order)\b",
    re.IGNORECASE,
)
_PROMO_NEWSLETTER_RE = re.compile(
    r"\b(?:unsubscribe|view in browser|manage (?:email )?preferences|"
    r"split bills|try paytm|refer\s*(?:&|and)\s*earn|webinar|"
    r"promo code|month-end valuation|mutual fund|retrenchment|"
    r"reservation reminder|security alert|new sign[- ]?in|"
    r"was successfully delivered|was delivered superfast|your receipt from airbnb)\b",
    re.IGNORECASE,
)

_KNOWN_FINANCIAL_DOMAINS = (
    "hdfcbank",
    "icicibank",
    "sbi",
    "axisbank",
    "kotak",
    "idfcfirstbank",
    "indusind",
    "yesbank",
    "americanexpress",
    "amex",
    "cred",
    "razorpay",
    "paytm",
    "phonepe",
    "amazonpay",
)


@dataclass(frozen=True, slots=True)
class ClassificationResult:
    """Output of deterministic email classification."""

    classification: EmailClassification
    confidence: Decimal
    reason: str


def classify_email_content(
    *,
    sender: str,
    sender_email: str | None,
    subject: str,
    body_text: str,
    has_attachments: bool = False,
    attachment_names: Sequence[str] = (),
) -> ClassificationResult:
    """Classify an email into a financial category using deterministic rules."""
    combined = f"{subject}\n{body_text}"
    has_amount = bool(_AMOUNT_RE.search(combined))
    has_tx_verb = bool(_TRANSACTION_VERB_RE.search(combined))
    sender_lower = f"{sender} {sender_email or ''}".lower()
    known_sender = any(domain in sender_lower for domain in _KNOWN_FINANCIAL_DOMAINS)

    if _OTP_RE.search(combined) and not has_tx_verb:
        return ClassificationResult(
            classification=EmailClassification.IGNORED,
            confidence=Decimal("0.950"),
            reason="otp_or_security_alert",
        )

    pdf_attached = has_attachments and any(
        name.lower().endswith(".pdf") for name in attachment_names
    )

    if (
        _PROMO_NEWSLETTER_RE.search(subject)
        and not pdf_attached
        and not known_sender
    ):
        return ClassificationResult(
            classification=EmailClassification.IGNORED,
            confidence=Decimal("0.940"),
            reason="promotional_or_delivery_or_security_noise",
        )

    if (
        _PROMO_NEWSLETTER_RE.search(combined)
        and not pdf_attached
        and not (has_tx_verb and has_amount)
    ):
        return ClassificationResult(
            classification=EmailClassification.IGNORED,
            confidence=Decimal("0.920"),
            reason="promotional_or_newsletter",
        )

    if _STATEMENT_RE.search(combined):
        conf = Decimal("0.960") if pdf_attached else Decimal("0.900")
        return ClassificationResult(
            classification=EmailClassification.STATEMENT,
            confidence=conf,
            reason="statement_keywords" + ("_with_pdf" if pdf_attached else ""),
        )

    if _SALARY_RE.search(combined) and (has_amount or has_tx_verb):
        return ClassificationResult(
            classification=EmailClassification.SALARY,
            confidence=Decimal("0.920"),
            reason="salary_credit_keywords",
        )

    if _REFUND_RE.search(combined) and has_amount:
        return ClassificationResult(
            classification=EmailClassification.REFUND,
            confidence=Decimal("0.900"),
            reason="refund_keywords_with_amount",
        )

    if _BILL_DUE_RE.search(combined) and (has_amount or known_sender):
        return ClassificationResult(
            classification=EmailClassification.BILL_REMINDER,
            confidence=Decimal("0.900"),
            reason="bill_due_keywords",
        )

    if _CARD_RE.search(combined) and (has_tx_verb or (has_amount and known_sender)):
        return ClassificationResult(
            classification=EmailClassification.CARD_ALERT,
            confidence=Decimal("0.920") if known_sender else Decimal("0.850"),
            reason="credit_card_transaction_keywords",
        )

    if _UPI_RE.search(combined) and has_tx_verb and has_amount:
        return ClassificationResult(
            classification=EmailClassification.UPI_ALERT,
            confidence=Decimal("0.900") if known_sender else Decimal("0.840"),
            reason="upi_transaction_keywords",
        )

    if _BANK_RE.search(combined) and has_tx_verb and has_amount:
        return ClassificationResult(
            classification=EmailClassification.BANK_ALERT,
            confidence=Decimal("0.900") if known_sender else Decimal("0.820"),
            reason="bank_account_transaction_keywords",
        )

    if _ORDER_RE.search(combined) and has_amount:
        return ClassificationResult(
            classification=EmailClassification.ORDER_RECEIPT,
            confidence=Decimal("0.800"),
            reason="order_or_receipt_with_amount",
        )

    if known_sender and has_amount and has_tx_verb:
        return ClassificationResult(
            classification=EmailClassification.OTHER,
            confidence=Decimal("0.700"),
            reason="known_sender_financial_signal",
        )

    return ClassificationResult(
        classification=EmailClassification.IGNORED,
        confidence=Decimal("0.850"),
        reason="no_financial_signal",
    )


class EmailClassificationService:
    """Classifies fetched RawFinancialRecord rows and updates pipeline status."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.record_repo = RawFinancialRecordRepository(session)

    def classify_record(self, record: RawFinancialRecord) -> RawFinancialRecord:
        """Apply deterministic classification rules to a RawFinancialRecord."""
        attachments = list(record.attachments or [])
        attachment_names = [att.filename for att in attachments]
        result = classify_email_content(
            sender=record.sender,
            sender_email=record.sender_email,
            subject=record.subject,
            body_text=record.raw_content or record.snippet or "",
            has_attachments=bool(attachments),
            attachment_names=attachment_names,
        )
        record.classification = result.classification
        record.classification_confidence = result.confidence
        record.classification_reason = result.reason
        record.processing_status = (
            RecordProcessingStatus.IGNORED
            if result.classification == EmailClassification.IGNORED
            else RecordProcessingStatus.CLASSIFIED
        )
        return record

    async def classify_pending_records(
        self,
        user_id: uuid.UUID,
        *,
        connection_id: uuid.UUID | None = None,
        limit: int = 100,
    ) -> list[RawFinancialRecord]:
        """Classify all ``fetched`` raw financial records for a user and commit."""
        pending = await self.record_repo.list_pending_for_stage(
            user_id,
            processing_status=RecordProcessingStatus.FETCHED,
            connection_id=connection_id,
            limit=limit,
        )
        for record in pending:
            self.classify_record(record)
        if pending:
            await self.session.commit()
        return pending
