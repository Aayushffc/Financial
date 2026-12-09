"""Unit tests for deterministic email classification and transaction extraction."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from app.infra.llm import GroqLLMClient
from app.models.raw_financial_record import EmailClassification, RawFinancialRecord
from app.services.ingestion import (
    TransactionExtractionService,
    classify_email_content,
    extract_transaction_deterministic,
)


def _make_record(
    *,
    sender: str = "alerts@hdfcbank.net",
    sender_email: str = "alerts@hdfcbank.net",
    subject: str,
    raw_content: str,
    classification: EmailClassification = EmailClassification.UNCLASSIFIED,
) -> RawFinancialRecord:
    return RawFinancialRecord(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        connection_id=uuid.uuid4(),
        source_record_id="m-1",
        gmail_message_id="m-1",
        sender=sender,
        sender_email=sender_email,
        subject=subject,
        received_at=datetime(2026, 12, 7, 15, 0, tzinfo=UTC),
        raw_content=raw_content,
        content_hash="abc123",
        classification=classification,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("sender", "subject", "body", "has_att", "atts", "expected"),
    [
        (
            "alerts@hdfcbank.net",
            "Alert: Credit Card Transaction",
            "INR 500.00 spent on your HDFC Bank Credit Card ending 4321 at BURGER KING.",
            False,
            [],
            EmailClassification.CARD_ALERT,
        ),
        (
            "alerts@icicibank.com",
            "UPI Transaction Alert",
            (
                "Rs. 1,250.00 debited from A/c XX9876 via UPI to swiggy@axisbank. "
                "UPI Ref 123456789012."
            ),
            False,
            [],
            EmailClassification.UPI_ALERT,
        ),
        (
            "alerts@sbi.co.in",
            "A/c XX1122 Debited",
            "Your Savings A/c XX1122 is debited for Rs. 15,000.00 via NEFT. Avl Bal INR 42,000.",
            False,
            [],
            EmailClassification.BANK_ALERT,
        ),
        (
            "statements@axisbank.com",
            "Your Axis Bank Credit Card E-Statement",
            "Please find attached your monthly credit card statement.",
            True,
            ["Axis_Card_Statement.pdf"],
            EmailClassification.STATEMENT,
        ),
        (
            "cards@hdfcbank.net",
            "Credit Card Payment Due Reminder",
            (
                "Total Amount Due: INR 18,400.00. Minimum Amount Due: INR 920.00. "
                "Due Date: 25-12-2026."
            ),
            False,
            [],
            EmailClassification.BILL_REMINDER,
        ),
        (
            "alerts@kotak.com",
            "Salary Credited",
            "Your salary credited for Dec 2026 of INR 1,20,000.00 in A/c XX5544.",
            False,
            [],
            EmailClassification.SALARY,
        ),
        (
            "payments@amazon.in",
            "Refund Processed",
            "Your refund of Rs. 799.00 has been credited back to your original payment method.",
            False,
            [],
            EmailClassification.REFUND,
        ),
        (
            "noreply@hdfcbank.net",
            "One Time Password (OTP) for Login",
            "Your OTP is 482910. Do not share it with anyone.",
            False,
            [],
            EmailClassification.IGNORED,
        ),
    ],
)
def test_classify_email_content_categories(
    sender: str,
    subject: str,
    body: str,
    has_att: bool,
    atts: list[str],
    expected: EmailClassification,
) -> None:
    """Verify deterministic classification across all financial and noise email categories."""
    result = classify_email_content(
        sender=sender,
        sender_email=sender,
        subject=subject,
        body_text=body,
        has_attachments=has_att,
        attachment_names=atts,
    )
    assert result.classification == expected


@pytest.mark.unit
def test_extract_transaction_deterministic_card_and_bill_fields() -> None:
    """Verify deterministic extractor parses amount, merchant, card hint, and bill due fields."""
    card_record = _make_record(
        subject="HDFC Credit Card Spent Alert",
        raw_content=(
            "INR 500.00 spent on Credit Card XX4321 at FRIES CORNER on 07-12-2026. "
            "UPI Ref 987654321098. Avl Bal INR 34,500.50."
        ),
        classification=EmailClassification.CARD_ALERT,
    )
    extracted = extract_transaction_deterministic(card_record)
    assert extracted.amount == Decimal("500.00")
    assert extracted.direction == "debit"
    assert extracted.kind == "expense"
    assert extracted.payment_method == "credit_card"
    assert extracted.account_hint == "4321"
    assert extracted.merchant_name == "FRIES CORNER"
    assert extracted.reference_number == "987654321098"
    assert extracted.available_balance == Decimal("34500.50")

    bill_record = _make_record(
        subject="Credit Card Bill Generated",
        raw_content=(
            "Card ending 8899. Total Amount Due: Rs. 18,400.00. "
            "Minimum Amount Due: Rs. 920.00. Due Date: 25-12-2026."
        ),
        classification=EmailClassification.BILL_REMINDER,
    )
    bill_extracted = extract_transaction_deterministic(bill_record)
    assert bill_extracted.total_due == Decimal("18400.00")
    assert bill_extracted.minimum_due == Decimal("920.00")
    assert bill_extracted.amount == Decimal("18400.00")
    assert str(bill_extracted.due_date) == "2026-12-25"
    assert bill_extracted.account_hint == "8899"


@pytest.mark.unit
async def test_extract_with_groq_llm_fallback_for_missing_fields() -> None:
    """Enrich ambiguous record fields via GroqLLMClient when deterministic regex misses."""

    def groq_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"amount": 649, "currency": "INR", "direction": "debit", '
                                '"kind": "expense", "merchant_name": "Netflix India", '
                                '"payment_method": "credit_card", "account_hint": "4321", '
                                '"reference_number": null}'
                            )
                        }
                    }
                ]
            },
        )

    ambiguous = _make_record(
        subject="Your monthly subscription charge",
        raw_content="Your subscription renewal of 649 was processed successfully today.",
        classification=EmailClassification.CARD_ALERT,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(groq_handler)) as mock_http:
        llm = GroqLLMClient(api_key="test-groq-key", http_client=mock_http)
        service = TransactionExtractionService(
            session=None,  # type: ignore[arg-type]
            llm_client=llm,
        )
        updated = await service.extract_for_record(ambiguous, use_llm_fallback=True)

    assert updated.extracted_payload is not None
    assert updated.extracted_payload["amount"] == "649"
    assert updated.extracted_payload["merchant_name"] == "Netflix India"
    assert updated.extracted_payload["extraction_method"] == "llm_groq"


@pytest.mark.unit
def test_promotional_emails_ignored_and_statements_do_not_fake_transactions() -> None:
    """Ensure promo emails are ignored and statements do not emit fake spend/income amounts."""
    promo = classify_email_content(
        sender="no-reply@paytm.com",
        sender_email="no-reply@paytm.com",
        subject="Going on a Trip with Friends? Try Paytm Split Bills",
        body_text="Split group expenses easily via Paytm. Unsubscribe anytime refxx5392.",
    )
    assert promo.classification == EmailClassification.IGNORED

    stmt_rec = _make_record(
        sender="credit_cards@icicibank.com",
        sender_email="credit_cards@icicibank.com",
        subject=(
            "Amazon Pay ICICI Bank Credit Card Statement for the period August 4 to September 3"
        ),
        raw_content=(
            "Credit Card XXXX-4004. Total Amount Due: INR 15,564.90. "
            "Cashback INR 900.00 credited to card account."
        ),
        classification=EmailClassification.STATEMENT,
    )
    stmt_extracted = extract_transaction_deterministic(stmt_rec)
    assert stmt_extracted.account_hint == "4004"
    assert stmt_extracted.total_due == Decimal("15564.90")
    assert stmt_extracted.amount is None
    assert stmt_extracted.direction is None
    assert stmt_extracted.merchant_name is None


@pytest.mark.unit
def test_boilerplate_footer_phrases_never_extracted_as_merchants() -> None:
    """Reject bank email footer boilerplate from becoming fake merchant names."""
    axis_card = _make_record(
        sender="alerts@axisbank.com",
        sender_email="alerts@axisbank.com",
        subject="INR 220 spent on credit card no. XX8879",
        raw_content=(
            "INR 220.00 spent on Axis Bank Credit Card no. XX8879 on 07-12-2026. "
            "We are happy to help you. Always at your service."
        ),
        classification=EmailClassification.CARD_ALERT,
    )
    axis_extracted = extract_transaction_deterministic(axis_card)
    assert axis_extracted.amount == Decimal("220.00")
    assert axis_extracted.merchant_name is None

    kotak_upi = _make_record(
        sender="bankalerts@kotak.com",
        sender_email="bankalerts@kotak.com",
        subject="UPI credit received successfully",
        raw_content=(
            "Rs. 400.00 credited to Kotak A/c XX6392 via UPI. "
            "Click here to read secure banking tips in your preferred language."
        ),
        classification=EmailClassification.UPI_ALERT,
    )
    kotak_extracted = extract_transaction_deterministic(kotak_upi)
    assert kotak_extracted.amount == Decimal("400.00")
    assert kotak_extracted.merchant_name is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("sender", "subject", "body"),
    [
        (
            "no-reply@accounts.google.com",
            "Security alert for aayushffc@gmail.com",
            "A new sign-in was detected on Windows device ref xx0212.",
        ),
        (
            "noreply@swiggy.in",
            "Your Swiggy order was successfully delivered",
            "Order #xx4017 delivered superfast. Rate your delivery partner.",
        ),
        (
            "express@airbnb.com",
            "Your receipt from Airbnb",
            "Receipt for reservation xx3965 in Goa. Reservation reminder included.",
        ),
    ],
)
def test_delivery_security_and_booking_noise_classified_ignored(
    sender: str,
    subject: str,
    body: str,
) -> None:
    """Non-ledger notifications without PDF statements classify as IGNORED pre-LLM."""
    result = classify_email_content(
        sender=sender,
        sender_email=sender,
        subject=subject,
        body_text=body,
    )
    assert result.classification == EmailClassification.IGNORED
