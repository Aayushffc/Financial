"""Unit tests for Gmail MIME message parser and history listing."""

import base64
from datetime import UTC, datetime

import httpx
import pytest

from app.infra.gmail import (
    GmailClient,
    GmailHistoryExpiredError,
    parse_gmail_message,
)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).rstrip(b"=").decode("ascii")


@pytest.mark.unit
def test_parse_multipart_gmail_message_with_attachment() -> None:
    """Parse nested MIME parts, RFC headers, UTC received_at, and PDF attachment metadata."""
    raw = {
        "id": "msg-001",
        "threadId": "thr-001",
        "historyId": "55512",
        "snippet": "Your HDFC Bank Credit Card statement is ready.",
        "labelIds": ["INBOX", "UNREAD"],
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "From", "value": "HDFC Bank <alerts@hdfcbank.net>"},
                {"name": "To", "value": "user@gmail.com"},
                {"name": "Subject", "value": "HDFC Credit Card Statement - Dec 2026"},
                {"name": "Date", "value": "Mon, 07 Dec 2026 10:30:00 +0530"},
            ],
            "parts": [
                {
                    "mimeType": "multipart/alternative",
                    "parts": [
                        {
                            "mimeType": "text/plain",
                            "body": {"data": _b64("Total Amount Due: INR 12,450.00")},
                        },
                        {
                            "mimeType": "text/html",
                            "body": {"data": _b64("<p>Total Amount Due: <b>INR 12,450.00</b></p>")},
                        },
                    ],
                },
                {
                    "mimeType": "application/pdf",
                    "filename": "Statement_Dec2026.pdf",
                    "body": {"attachmentId": "att-xyz", "size": 102400},
                },
            ],
        },
    }

    parsed = parse_gmail_message(raw)
    assert parsed.gmail_message_id == "msg-001"
    assert parsed.sender_email == "alerts@hdfcbank.net"
    assert parsed.subject == "HDFC Credit Card Statement - Dec 2026"
    assert parsed.received_at == datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
    assert parsed.body_text == "Total Amount Due: INR 12,450.00"
    assert parsed.label_ids == ["INBOX", "UNREAD"]
    assert len(parsed.attachments) == 1
    assert parsed.attachments[0].filename == "Statement_Dec2026.pdf"
    assert parsed.attachments[0].attachment_id == "att-xyz"


@pytest.mark.unit
def test_parse_html_only_message_falls_back_to_extracted_text() -> None:
    """Convert HTML-only bodies to readable text while skipping style/script blocks."""
    raw = {
        "id": "msg-002",
        "internalDate": "1796630400000",
        "payload": {
            "mimeType": "text/html",
            "headers": [
                {"name": "From", "value": "noreply@icicibank.com"},
                {"name": "Subject", "value": "UPI Alert"},
            ],
            "body": {
                "data": _b64(
                    "<html><head><style>.x{color:red}</style></head>"
                    "<body><p>Rs. 500.00 debited via UPI to Cafe Fries.</p></body></html>"
                )
            },
        },
    }

    parsed = parse_gmail_message(raw)
    assert "color:red" not in parsed.body_text
    assert "Rs. 500.00 debited via UPI to Cafe Fries." in parsed.body_text


@pytest.mark.unit
async def test_gmail_client_history_and_expired_cursor() -> None:
    """Deduplicate messageAdded IDs and translate 404 historyId into GmailHistoryExpiredError."""

    def handler(request: httpx.Request) -> httpx.Response:
        start_id = request.url.params.get("startHistoryId")
        if start_id == "expired-1":
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        return httpx.Response(
            200,
            json={
                "historyId": "900",
                "history": [
                    {
                        "messagesAdded": [
                            {"message": {"id": "m1"}},
                            {"message": {"id": "m2"}},
                        ]
                    },
                    {"messagesAdded": [{"message": {"id": "m1"}}]},
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        client = GmailClient(http_client=mock_http)
        ids, next_page, latest = await client.list_history_message_ids(
            "token",
            start_history_id="800",
        )
        assert ids == ["m1", "m2"]
        assert next_page is None
        assert latest == "900"

        with pytest.raises(GmailHistoryExpiredError):
            await client.list_history_message_ids("token", start_history_id="expired-1")
