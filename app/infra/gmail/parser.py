"""Parser for raw Gmail API message payloads, MIME parts, and RFC headers."""

import base64
import html
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any


@dataclass(frozen=True, slots=True)
class GmailAttachmentMeta:
    """Metadata describing an email attachment (without downloading binary bytes)."""

    filename: str
    mime_type: str
    attachment_id: str | None = None
    size: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize attachment metadata for JSONB storage."""
        return {
            "filename": self.filename,
            "mime_type": self.mime_type,
            "attachment_id": self.attachment_id,
            "size": self.size,
        }


@dataclass(frozen=True, slots=True)
class ParsedGmailMessage:
    """Normalized representation of a Gmail API ``format=full`` message."""

    gmail_message_id: str
    gmail_thread_id: str | None
    history_id: str | None
    sender: str
    sender_email: str | None
    recipient: str | None
    subject: str
    received_at: datetime
    snippet: str
    body_text: str
    body_html: str | None
    label_ids: list[str] = field(default_factory=list)
    attachments: list[GmailAttachmentMeta] = field(default_factory=list)
    raw_headers: dict[str, str] = field(default_factory=dict)


class _HTMLTextExtractor(HTMLParser):
    """Lightweight HTML-to-text extractor skipping script and style blocks."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        lower = tag.lower()
        if lower in {"script", "style", "head"}:
            self._skip_depth += 1
        elif lower in {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4"}:
            self._chunks.append("\n")
        elif lower in {"td", "th"}:
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style", "head"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower in {"p", "div", "tr", "li"}:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        joined = html.unescape("".join(self._chunks))
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in joined.splitlines()]
        return "\n".join(line for line in lines if line)


def _decode_base64url(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("latin-1", errors="replace")


def _decode_mime_header(value: str) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return value.strip()


def _html_to_text(raw_html: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def _parse_received_at(date_header: str | None, internal_date_ms: str | int | None) -> datetime:
    if date_header:
        try:
            parsed = parsedate_to_datetime(date_header)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
        except (TypeError, ValueError):
            pass

    if internal_date_ms is not None:
        try:
            millis = int(internal_date_ms)
            return datetime.fromtimestamp(millis / 1000.0, tz=UTC)
        except (TypeError, ValueError):
            pass

    return datetime.now(UTC)


def _walk_mime_parts(
    part: dict[str, Any],
    plain_parts: list[str],
    html_parts: list[str],
    attachments: list[GmailAttachmentMeta],
) -> None:
    mime_type = str(part.get("mimeType") or "").lower()
    filename = str(part.get("filename") or "").strip()
    raw_body = part.get("body")
    body: dict[str, Any] = raw_body if isinstance(raw_body, dict) else {}
    body_data = body.get("data")
    attachment_id = body.get("attachmentId")
    size = int(body.get("size") or 0)

    if filename or (attachment_id and mime_type not in {"text/plain", "text/html"}):
        attachments.append(
            GmailAttachmentMeta(
                filename=filename or "attachment",
                mime_type=mime_type or "application/octet-stream",
                attachment_id=str(attachment_id) if attachment_id else None,
                size=size,
            )
        )
    elif isinstance(body_data, str) and body_data:
        decoded = _decode_base64url(body_data)
        if mime_type == "text/plain":
            plain_parts.append(decoded)
        elif mime_type == "text/html":
            html_parts.append(decoded)

    subparts = part.get("parts")
    if isinstance(subparts, list):
        for child in subparts:
            if isinstance(child, dict):
                _walk_mime_parts(child, plain_parts, html_parts, attachments)


def parse_gmail_message(raw_message: dict[str, Any]) -> ParsedGmailMessage:
    """Parse a raw Gmail REST message resource into structured headers, text, and attachments."""
    msg_id = str(raw_message.get("id") or "")
    thread_id = raw_message.get("threadId")
    history_id = raw_message.get("historyId")
    snippet = html.unescape(str(raw_message.get("snippet") or "")).strip()
    label_ids = [
        lbl
        for lbl in (raw_message.get("labelIds") or [])
        if isinstance(lbl, str)
    ]

    raw_payload = raw_message.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    raw_headers: dict[str, str] = {}
    for header in payload.get("headers") or []:
        if not isinstance(header, dict):
            continue
        name = header.get("name")
        val = header.get("value")
        if isinstance(name, str) and isinstance(val, str):
            raw_headers[name.lower()] = _decode_mime_header(val)

    sender = raw_headers.get("from", "")
    _, parsed_addr = parseaddr(sender)
    sender_email = parsed_addr.strip().lower() if parsed_addr else None

    recipient = raw_headers.get("to") or None
    subject = raw_headers.get("subject", "")
    received_at = _parse_received_at(raw_headers.get("date"), raw_message.get("internalDate"))

    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[GmailAttachmentMeta] = []
    if payload:
        _walk_mime_parts(payload, plain_parts, html_parts, attachments)

    body_html = "\n".join(html_parts).strip() or None
    body_text = "\n".join(part.strip() for part in plain_parts if part.strip()).strip()
    if not body_text and body_html:
        body_text = _html_to_text(body_html)
    if not body_text:
        body_text = snippet

    return ParsedGmailMessage(
        gmail_message_id=msg_id,
        gmail_thread_id=str(thread_id) if thread_id is not None else None,
        history_id=str(history_id) if history_id is not None else None,
        sender=sender,
        sender_email=sender_email,
        recipient=recipient,
        subject=subject,
        received_at=received_at,
        snippet=snippet,
        body_text=body_text,
        body_html=body_html,
        label_ids=label_ids,
        attachments=attachments,
        raw_headers=raw_headers,
    )
