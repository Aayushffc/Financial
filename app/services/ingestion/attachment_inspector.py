"""In-memory inspection for downloaded email attachments and generic password hints."""

import csv
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Literal

from pypdf import PdfReader
from pypdf.errors import PdfReadError

DetectedFormat = Literal["pdf", "csv", "zip", "unknown"]

_PASSWORD_SENTENCE_RE = re.compile(
    r"([^.\n]{0,200}\b(?:password|passcode|protected|to open|to view|unlock)\b[^.\n]{0,200})",
    re.IGNORECASE,
)
_GENERIC_RULE_CUE_RE = re.compile(
    r"\b(?:first\s+\d+|last\s+\d+|ddmm|mmdd|yyyy|date of birth|dob|customer\s*id|pan\b|"
    r"uppercase|lowercase|alphanumeric|digits|characters|registered\s+mobile|card\s+number)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class AttachmentInspectionResult:
    """Metadata, content hash, and parser readiness check for a downloaded attachment."""

    filename: str
    mime_type: str
    declared_size: int
    byte_length: int
    content_hash: str
    detected_format: DetectedFormat
    parser_readable: bool
    is_password_protected: bool
    password_hint: str | None = None
    summary_details: dict[str, Any] = field(default_factory=dict)


def compute_sha256(data: bytes) -> str:
    """Compute SHA-256 hex digest for attachment bytes."""
    return hashlib.sha256(data).hexdigest()


def extract_password_hint(email_text: str) -> str | None:
    """Extract generic statement password instructions from email text.

    Only returns generic rule instructions (such as 'first 4 letters of your name
    followed by DDMMYYYY'); avoids matching short standalone secrets or passwords.
    """
    if not email_text:
        return None

    for match in _PASSWORD_SENTENCE_RE.finditer(email_text):
        sentence = re.sub(r"\s+", " ", match.group(1)).strip(" :-\t")
        if _GENERIC_RULE_CUE_RE.search(sentence):
            return sentence[:255]
    return None


def _detect_format(filename: str, mime_type: str) -> DetectedFormat:
    lower_name = filename.lower()
    lower_mime = mime_type.lower()
    if lower_name.endswith(".pdf") or "pdf" in lower_mime:
        return "pdf"
    if lower_name.endswith(".csv") or "csv" in lower_mime:
        return "csv"
    if lower_name.endswith(".zip") or "zip" in lower_mime:
        return "zip"
    return "unknown"


def inspect_attachment_bytes(
    *,
    filename: str,
    mime_type: str,
    declared_size: int,
    data: bytes,
    email_body_text: str = "",
) -> AttachmentInspectionResult:
    """Verify hash and parser openability of PDF, CSV, or ZIP bytes in memory."""
    fmt = _detect_format(filename, mime_type)
    content_hash = compute_sha256(data)
    byte_length = len(data)
    password_hint = extract_password_hint(email_body_text)

    details: dict[str, Any] = {}
    if fmt == "pdf":
        readable, encrypted, details = _inspect_pdf(data)
    elif fmt == "csv":
        readable, encrypted, details = _inspect_csv(data)
    elif fmt == "zip":
        readable, encrypted, details = _inspect_zip(data)
    else:
        readable, encrypted = False, False

    return AttachmentInspectionResult(
        filename=filename,
        mime_type=mime_type,
        declared_size=declared_size,
        byte_length=byte_length,
        content_hash=content_hash,
        detected_format=fmt,
        parser_readable=readable,
        is_password_protected=encrypted,
        password_hint=password_hint if encrypted or fmt in {"pdf", "zip"} else None,
        summary_details=details,
    )


def _inspect_pdf(data: bytes) -> tuple[bool, bool, dict[str, Any]]:
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            return True, True, {"page_count": None}
        return True, False, {"page_count": len(reader.pages)}
    except (PdfReadError, Exception):
        return False, False, {}


def _inspect_csv(data: bytes) -> tuple[bool, bool, dict[str, Any]]:
    if not data:
        return False, False, {}
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1", errors="replace")

    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error:
        return False, False, {}
    return bool(rows), False, {"row_count": len(rows)}


def _inspect_zip(data: bytes) -> tuple[bool, bool, dict[str, Any]]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            encrypted = any((info.flag_bits & 0x1) != 0 for info in infos)
            entry_names = [info.filename for info in infos[:20]]
            if not encrypted:
                corrupt_entry = archive.testzip()
                if corrupt_entry is not None:
                    return False, False, {"corrupt_entry": corrupt_entry}
            return True, encrypted, {"entry_count": len(infos), "entries": entry_names}
    except (zipfile.BadZipFile, Exception):
        return False, False, {}
