"""Unit tests for Gmail attachment downloading, parser inspection, hashes, and search queries."""

import base64
import hashlib
import io
import zipfile

import httpx
import pytest
from pypdf import PdfWriter

from app.core.exceptions import ExternalServiceError, UnauthorizedError
from app.infra.gmail import GmailClient, parse_gmail_message
from app.services.ingestion import (
    build_default_financial_query,
    compute_sha256,
    extract_password_hint,
    filter_safe_headers,
    inspect_attachment_bytes,
    redact_sensitive_content,
)


def _make_pdf_bytes(*, password: str | None = None) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    if password is not None:
        writer.encrypt(password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@pytest.mark.unit
async def test_gmail_client_get_attachment_decoding_and_errors() -> None:
    """Decode base64url attachment payloads cleanly and map Gmail HTTP/payload errors."""
    sample_pdf = _make_pdf_bytes()
    encoded_pdf = _b64url(sample_pdf)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == "Bearer expired":
            return httpx.Response(401)
        if request.url.path.endswith("/attachments/att-ok"):
            return httpx.Response(200, json={"size": len(sample_pdf), "data": encoded_pdf})
        if request.url.path.endswith("/attachments/att-missing"):
            return httpx.Response(200, json={"size": 10})
        if request.url.path.endswith("/attachments/att-bad-b64"):
            return httpx.Response(200, json={"size": 5, "data": "%%%invalid%%%"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        client = GmailClient(http_client=mock_http)

        raw = await client.get_attachment("valid", "msg-1", "att-ok")
        assert raw == sample_pdf

        with pytest.raises(UnauthorizedError):
            await client.get_attachment("expired", "msg-1", "att-ok")

        with pytest.raises(ExternalServiceError, match="missing data"):
            await client.get_attachment("valid", "msg-1", "att-missing")

        with pytest.raises(ExternalServiceError, match="base64url decoded"):
            await client.get_attachment("valid", "msg-1", "att-bad-b64")

        with pytest.raises(ExternalServiceError):
            await client.get_attachment("valid", "msg-1", "att-404")


@pytest.mark.unit
def test_build_default_financial_query_is_configurable() -> None:
    """Combine configurable integer lookback days and financial keyword groups."""
    default_query = build_default_financial_query()
    assert default_query.startswith("newer_than:365d ")
    assert "{debited credited transaction UPI}" in default_query
    assert "{statement bill payment due}" in default_query
    assert " OR " in default_query

    custom_query = build_default_financial_query(
        lookback_days=90,
        query_groups=["{UPI credit card}", "{statement}"],
    )
    assert custom_query == "newer_than:90d ({UPI credit card} OR {statement})"


@pytest.mark.unit
def test_redact_sensitive_content_and_filter_safe_headers() -> None:
    """Mask full 12-18 digit card/account numbers and PAN while keeping last 4 digits."""
    raw = (
        "Spent INR 500.00 using card 4111 2222 3333 4444 at Cafe. "
        "PAN ABCDE1234F verified. Ref 1234567890."
    )
    redacted = redact_sensitive_content(raw)
    assert "4111 2222 3333" not in redacted
    assert "XXXX4444" in redacted
    assert "ABCDE1234F" not in redacted
    assert "[REDACTED_PAN]" in redacted
    assert "INR 500.00" in redacted

    headers = filter_safe_headers(
        {
            "from": "HDFC <alerts@hdfcbank.net>",
            "subject": "Alert",
            "dkim-signature": "v=1; a=rsa-sha256; ...",
            "x-custom-secret": "nope",
        }
    )
    assert headers == {"from": "HDFC <alerts@hdfcbank.net>", "subject": "Alert"}


@pytest.mark.unit
def test_inspect_pdf_csv_zip_and_password_hints() -> None:
    """Verify hash calculation, parser readability, and encryption checks across formats."""
    # 1. Normal PDF
    normal_pdf = _make_pdf_bytes()
    pdf_res = inspect_attachment_bytes(
        filename="statement.pdf",
        mime_type="application/pdf",
        declared_size=len(normal_pdf),
        data=normal_pdf,
    )
    assert pdf_res.detected_format == "pdf"
    assert pdf_res.parser_readable is True
    assert pdf_res.is_password_protected is False
    assert pdf_res.byte_length == len(normal_pdf)
    assert pdf_res.content_hash == hashlib.sha256(normal_pdf).hexdigest()
    assert pdf_res.summary_details["page_count"] == 1

    # 2. Password-protected PDF + email password hint extraction
    enc_pdf = _make_pdf_bytes(password="TEST1995")
    hint_email = (
        "Dear Customer, your e-statement is attached. "
        "The password to open this PDF is the first 4 letters of your name in UPPERCASE "
        "followed by your date of birth in DDMMYYYY format."
    )
    enc_res = inspect_attachment_bytes(
        filename="hdfc_statement.pdf",
        mime_type="application/pdf",
        declared_size=len(enc_pdf),
        data=enc_pdf,
        email_body_text=hint_email,
    )
    assert enc_res.parser_readable is True
    assert enc_res.is_password_protected is True
    assert enc_res.password_hint is not None
    assert "DDMMYYYY" in enc_res.password_hint

    # 3. CSV attachment
    csv_bytes = b"Date,Description,Debit,Credit\n2026-12-01,Fries,500.00,\n"
    csv_res = inspect_attachment_bytes(
        filename="transactions.csv",
        mime_type="text/csv",
        declared_size=len(csv_bytes),
        data=csv_bytes,
    )
    assert csv_res.detected_format == "csv"
    assert csv_res.parser_readable is True
    assert csv_res.is_password_protected is False
    assert csv_res.summary_details["row_count"] == 2

    # 4. ZIP attachment containing PDF + CSV
    zip_bytes = _make_zip_bytes({"stmt.pdf": normal_pdf, "tx.csv": csv_bytes})
    zip_res = inspect_attachment_bytes(
        filename="archive.zip",
        mime_type="application/zip",
        declared_size=len(zip_bytes),
        data=zip_bytes,
    )
    assert zip_res.detected_format == "zip"
    assert zip_res.parser_readable is True
    assert zip_res.is_password_protected is False
    assert zip_res.summary_details["entry_count"] == 2
    assert compute_sha256(zip_bytes) == zip_res.content_hash


@pytest.mark.unit
def test_multiple_attachments_and_no_attachments_metadata() -> None:
    """Verify MIME parser handles emails with 0 attachments and emails with 3 attachments."""
    no_att = parse_gmail_message(
        {
            "id": "no-att",
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "alerts@sbi.co.in"},
                    {"name": "Subject", "value": "Debited INR 200"},
                ],
                "body": {"data": _b64url(b"INR 200 debited.")},
            },
        }
    )
    assert no_att.attachments == []

    multi_att = parse_gmail_message(
        {
            "id": "multi-att",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [
                    {"name": "From", "value": "statements@icicibank.com"},
                    {"name": "Subject", "value": "Monthly Statements"},
                ],
                "parts": [
                    {
                        "mimeType": "text/plain",
                        "body": {"data": _b64url(b"Use Customer ID + DDMM to unlock.")},
                    },
                    {
                        "mimeType": "application/pdf",
                        "filename": "card.pdf",
                        "body": {"attachmentId": "a1", "size": 100},
                    },
                    {
                        "mimeType": "text/csv",
                        "filename": "bank.csv",
                        "body": {"attachmentId": "a2", "size": 200},
                    },
                    {
                        "mimeType": "application/zip",
                        "filename": "bundle.zip",
                        "body": {"attachmentId": "a3", "size": 300},
                    },
                ],
            },
        }
    )
    assert len(multi_att.attachments) == 3
    assert [a.filename for a in multi_att.attachments] == ["card.pdf", "bank.csv", "bundle.zip"]
    hint = extract_password_hint(multi_att.body_text)
    assert hint is not None
    assert "Customer ID" in hint
