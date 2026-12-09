"""Batch 1 Financial Document Intelligence: sanitization, OTP filtering, and PDF parsing."""

import base64
import binascii
import hashlib
import io
import re
import uuid
from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ai_security import redact_sensitive_financial_text
from app.core.exceptions import DomainValidationError, NotFoundError
from app.infra.gmail import GmailClient
from app.models.email_attachment import AttachmentProcessingStatus, EmailAttachment
from app.models.financial_document import (
    DocumentChunk,
    DocumentIndexingStatus,
    DocumentSourceOrigin,
    FinancialDocument,
    FinancialDocumentType,
)
from app.models.raw_financial_record import EmailClassification, RawFinancialRecord
from app.models.user import User
from app.modules.rag.schemas import (
    DocumentChunkResponse,
    EmailAttachmentDocumentItem,
    EmailAttachmentDocumentListResponse,
    EmailAttachmentIngestRequest,
    FinancialDocumentIngestResponse,
    FinancialDocumentListResponse,
    FinancialDocumentResponse,
    PdfDocumentIngestRequest,
    RagBatchPromoteRequest,
    RagBatchPromoteResponse,
    TextDocumentIngestRequest,
)
from app.repositories.email_attachment_repository import EmailAttachmentRepository
from app.repositories.financial_document_repository import (
    DocumentChunkRepository,
    FinancialDocumentRepository,
)
from app.repositories.raw_financial_record_repository import RawFinancialRecordRepository
from app.services.integration_service import IntegrationService

_OTP_SIGNAL_RE = re.compile(
    r"\b(?:otp|one[-\s]?time\s+password|verification\s+code|security\s+code|login\s+code)\b",
    re.IGNORECASE,
)
_FINANCIAL_SUBSTANCE_RE = re.compile(
    r"\b(?:statement|invoice|receipt|annual\s+fee|maintenance\s+charge|interest\s+rate|"
    r"billing\s+cycle|due\s+date|opening\s+balance|closing\s+balance|subscription\s+renew|"
    r"policy|tax\s+invoice|gst)\b",
    re.IGNORECASE,
)


def is_otp_or_noise_text(title: str, text: str, *, classification: str | None = None) -> str | None:
    """Return a skip reason if the text is an OTP or ignored non-financial notice."""
    if classification == EmailClassification.IGNORED.value:
        return "ignored_email_classification"
    combined = f"{title}\n{text}"
    if _OTP_SIGNAL_RE.search(combined) and not _FINANCIAL_SUBSTANCE_RE.search(combined):
        return "otp_or_verification_code"
    if len(text.strip()) < 15:
        return "insufficient_text_content"
    return None


def sanitize_document_text(raw_text: str) -> str:
    """Clean whitespace and mask sensitive card PAN/CVV tokens while preserving amounts & facts."""
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = redact_sensitive_financial_text(cleaned)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in cleaned.splitlines()]
    # Collapse >2 consecutive blank lines cleanly.
    normalized_lines: list[str] = []
    blank_streak = 0
    for line in lines:
        if not line:
            blank_streak += 1
            if blank_streak <= 1:
                normalized_lines.append("")
        else:
            blank_streak = 0
            normalized_lines.append(line)
    return "\n".join(normalized_lines).strip()


def extract_pdf_text_in_memory(
    pdf_bytes: bytes,
    *,
    password: str | None = None,
) -> tuple[str, int]:
    """Extract page-tagged text from PDF bytes in memory without storing the PDF file."""
    if not pdf_bytes:
        raise DomainValidationError("PDF content cannot be empty")
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes), strict=False)
        if reader.is_encrypted:
            if not password:
                raise DomainValidationError(
                    "PDF is password-protected; provide password to parse in memory"
                )
            decrypt_status = reader.decrypt(password)
            if decrypt_status == 0:
                raise DomainValidationError("Invalid PDF password")
        page_count = len(reader.pages)
        if page_count == 0:
            raise DomainValidationError("PDF contains zero pages")
        page_blocks: list[str] = []
        for idx, page in enumerate(reader.pages, start=1):
            page_text = (page.extract_text() or "").strip()
            if page_text:
                page_blocks.append(f"[Page {idx}]\n{page_text}")
    except DomainValidationError:
        raise
    except PdfReadError as exc:
        raise DomainValidationError(f"Unable to parse PDF content: {exc}") from exc

    extracted = "\n\n".join(page_blocks).strip()
    if not extracted:
        raise DomainValidationError("No extractable text found in PDF")
    return extracted, page_count


def classify_document_type(
    *,
    title: str,
    text: str,
    explicit: FinancialDocumentType | None = None,
) -> FinancialDocumentType:
    """Infer semantic ``FinancialDocumentType`` from title and extracted text."""
    if explicit is not None:
        return explicit
    combined = f"{title}\n{text}".lower()
    if re.search(
        r"\b(?:credit\s+card\s+statement|card\s+statement|minimum\s+amount\s+due)\b",
        combined,
    ):
        return FinancialDocumentType.CREDIT_CARD_STATEMENT
    if re.search(
        r"\b(?:bank\s+statement|account\s+statement|opening\s+balance|closing\s+balance)\b",
        combined,
    ):
        return FinancialDocumentType.BANK_STATEMENT
    if re.search(r"\b(?:tax\s+invoice|invoice\s*(?:no|number|#)|gstin)\b", combined):
        return FinancialDocumentType.INVOICE
    if re.search(r"\b(?:receipt|order\s+summary|payment\s+receipt)\b", combined):
        return FinancialDocumentType.RECEIPT
    if re.search(
        r"\b(?:fee|maintenance\s+charge|interest\s+calculation|schedule\s+of\s+charges)\b",
        combined,
    ):
        return FinancialDocumentType.FEE_EXPLANATION
    if re.search(r"\b(?:subscription|auto[-\s]?renew|plan\s+renewal)\b", combined):
        return FinancialDocumentType.SUBSCRIPTION_NOTICE
    if re.search(r"\b(?:form\s*16|tds|income\s+tax|tax\s+statement)\b", combined):
        return FinancialDocumentType.TAX_DOCUMENT
    if re.search(
        r"\b(?:bank\s+notice|policy\s+update|terms\s+update|revision\s+in\s+charges)\b",
        combined,
    ):
        return FinancialDocumentType.BANK_NOTICE
    return FinancialDocumentType.FINANCIAL_EMAIL


def serialize_chunk(chunk: DocumentChunk) -> DocumentChunkResponse:
    """Serialize a ``DocumentChunk`` ORM row without exposing large raw float vectors."""
    return DocumentChunkResponse(
        id=chunk.id,
        document_id=chunk.document_id,
        chunk_index=chunk.chunk_index,
        section_type=chunk.section_type,
        page_number=chunk.page_number,
        chunk_text=chunk.chunk_text,
        token_count=chunk.token_count,
        chunk_hash=chunk.chunk_hash,
        has_embedding=chunk.embedding is not None,
        chunk_metadata=chunk.chunk_metadata,
    )


def serialize_document(
    doc: FinancialDocument,
    *,
    include_chunks: bool = False,
    chunks: list[DocumentChunk] | None = None,
) -> FinancialDocumentResponse:
    """Serialize a ``FinancialDocument`` without triggering lazy-loads on async sessions."""
    chunk_rows: list[DocumentChunk] = []
    if chunks is not None:
        chunk_rows = chunks
    elif include_chunks:
        chunk_rows = list(doc.chunks)

    return FinancialDocumentResponse(
        id=doc.id,
        account_id=doc.account_id,
        statement_id=doc.statement_id,
        raw_financial_record_id=doc.raw_financial_record_id,
        document_type=doc.document_type,
        source_origin=doc.source_origin,
        title=doc.title,
        document_date=doc.document_date,
        source_ref=doc.source_ref,
        content_hash=doc.content_hash,
        clean_text=doc.clean_text,
        page_count=doc.page_count,
        indexing_status=doc.indexing_status,
        embedding_model=doc.embedding_model,
        embedding_version=doc.embedding_version,
        chunk_count=doc.chunk_count,
        doc_metadata=doc.doc_metadata,
        created_at=doc.created_at,
        updated_at=doc.updated_at,
        chunks=[serialize_chunk(c) for c in chunk_rows],
    )


class DocumentIntelligenceService:
    """Prepares clean, redacted, traceable text documents from emails, receipts, and PDFs."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        embedding_service: Any | None = None,
        gmail_client: GmailClient | None = None,
    ) -> None:
        """Initialize the document intelligence service with session repositories."""
        self.session = session
        self.doc_repo = FinancialDocumentRepository(session)
        self.chunk_repo = DocumentChunkRepository(session)
        self.raw_record_repo = RawFinancialRecordRepository(session)
        self.attachment_repo = EmailAttachmentRepository(session)
        self.integration_service = IntegrationService(session)
        self.gmail_client = gmail_client or GmailClient()
        self._embedding_service = embedding_service

    async def ingest_text_document(
        self,
        user: User,
        payload: TextDocumentIngestRequest,
        *,
        page_count: int | None = None,
        classification_hint: str | None = None,
    ) -> FinancialDocumentIngestResponse:
        """Sanitize, filter OTPs, detect unchanged content, and optionally chunk+embed."""
        skip_reason = is_otp_or_noise_text(
            payload.title,
            payload.raw_text,
            classification=classification_hint,
        )
        if skip_reason is not None:
            return FinancialDocumentIngestResponse(
                document=None,
                skipped=True,
                skip_reason=skip_reason,
            )

        clean_text = sanitize_document_text(payload.raw_text)
        content_hash = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
        doc_type = classify_document_type(
            title=payload.title,
            text=clean_text,
            explicit=payload.document_type,
        )
        source_ref = payload.source_ref.strip()

        existing = await self.doc_repo.get_by_source_ref(
            user.id,
            source_ref,
            include_chunks=True,
        )
        if existing is not None and existing.content_hash == content_hash:
            embedded_chunks = 0
            if (
                payload.auto_index
                and self._embedding_service is not None
                and existing.indexing_status != DocumentIndexingStatus.EMBEDDED
            ):
                embed_res = await self._embedding_service.embed_document(user, existing.id)
                embedded_chunks = embed_res.embedded_chunks
                existing = await self.doc_repo.get_by_id_for_user(
                    existing.id,
                    user.id,
                    include_chunks=True,
                )
            assert existing is not None
            return FinancialDocumentIngestResponse(
                document=serialize_document(existing, include_chunks=True),
                unchanged=True,
                embedded_chunks=embedded_chunks,
            )

        if existing is not None:
            existing.title = payload.title.strip()[:255]
            existing.document_type = doc_type
            existing.source_origin = payload.source_origin
            existing.document_date = payload.document_date
            existing.account_id = payload.account_id
            existing.statement_id = payload.statement_id
            existing.raw_financial_record_id = payload.raw_financial_record_id
            existing.content_hash = content_hash
            existing.clean_text = clean_text
            existing.page_count = page_count
            existing.indexing_status = DocumentIndexingStatus.PENDING
            existing.chunk_count = 0
            existing.doc_metadata = dict(payload.metadata)
            await self.chunk_repo.delete_by_document(existing.id, user.id)
            existing.chunks = []
            await self.doc_repo.flush()
            await self.doc_repo.refresh(existing, attribute_names=["updated_at"])
            doc = existing
        else:
            doc = FinancialDocument(
                user_id=user.id,
                account_id=payload.account_id,
                statement_id=payload.statement_id,
                raw_financial_record_id=payload.raw_financial_record_id,
                document_type=doc_type,
                source_origin=payload.source_origin,
                title=payload.title.strip()[:255],
                document_date=payload.document_date,
                source_ref=source_ref,
                content_hash=content_hash,
                clean_text=clean_text,
                page_count=page_count,
                indexing_status=DocumentIndexingStatus.PENDING,
                chunk_count=0,
                doc_metadata=dict(payload.metadata),
            )
            doc.chunks = []
            await self.doc_repo.add(doc)

        embedded_chunks = 0
        if payload.auto_index and self._embedding_service is not None:
            embed_res = await self._embedding_service.embed_document(user, doc.id)
            embedded_chunks = embed_res.embedded_chunks
            reloaded = await self.doc_repo.get_by_id_for_user(
                doc.id,
                user.id,
                include_chunks=True,
            )
            if reloaded is not None:
                doc = reloaded

        return FinancialDocumentIngestResponse(
            document=serialize_document(doc, include_chunks=True),
            unchanged=False,
            embedded_chunks=embedded_chunks,
        )

    async def ingest_pdf_document(
        self,
        user: User,
        payload: PdfDocumentIngestRequest,
    ) -> FinancialDocumentIngestResponse:
        """Decode base64 PDF bytes in memory, extract clean text, and discard raw binary."""
        try:
            pdf_bytes = base64.b64decode(payload.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise DomainValidationError("content_base64 must be valid base64 data") from exc

        extracted_text, page_count = extract_pdf_text_in_memory(
            pdf_bytes,
            password=payload.password,
        )
        file_sha = hashlib.sha256(pdf_bytes).hexdigest()
        source_ref = (
            payload.source_ref.strip()
            if payload.source_ref
            else f"pdf:{file_sha}:{payload.file_name.strip()}"
        )[:255]
        origin = (
            DocumentSourceOrigin.STATEMENT_PDF
            if payload.statement_id is not None
            else DocumentSourceOrigin.UPLOADED_PDF
        )
        text_req = TextDocumentIngestRequest(
            title=payload.title,
            raw_text=extracted_text,
            source_ref=source_ref,
            document_type=payload.document_type,
            source_origin=origin,
            document_date=payload.document_date,
            account_id=payload.account_id,
            statement_id=payload.statement_id,
            metadata={**payload.metadata, "file_name": payload.file_name, "pdf_sha256": file_sha},
            auto_index=payload.auto_index,
        )
        return await self.ingest_text_document(user, text_req, page_count=page_count)

    async def ingest_raw_record(
        self,
        user: User,
        raw_record_id: uuid.UUID,
        *,
        auto_index: bool = True,
    ) -> FinancialDocumentIngestResponse:
        """Promote a stored ``RawFinancialRecord`` into a clean searchable document."""
        record: RawFinancialRecord | None = await self.raw_record_repo.get_by_id_for_user(
            raw_record_id,
            user.id,
            include_attachments=False,
        )
        if record is None:
            raise NotFoundError("Raw financial record not found")

        text_body = record.raw_content or record.snippet or record.subject or ""
        req = TextDocumentIngestRequest(
            title=record.subject or "Financial Email",
            raw_text=text_body,
            source_ref=f"raw_record:{record.id}",
            document_type=None,
            source_origin=DocumentSourceOrigin.GMAIL_EMAIL,
            document_date=record.received_at,
            raw_financial_record_id=record.id,
            metadata={
                "sender": record.sender_email or record.sender,
                "classification": record.classification.value,
                "gmail_message_id": record.gmail_message_id,
            },
            auto_index=auto_index,
        )
        return await self.ingest_text_document(
            user,
            req,
            classification_hint=record.classification.value,
        )

    async def list_documents(
        self,
        user: User,
        *,
        document_type: FinancialDocumentType | None = None,
        indexing_status: DocumentIndexingStatus | None = None,
        account_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> FinancialDocumentListResponse:
        """List processed FinancialDocuments owned by ``user``."""
        rows, total = await self.doc_repo.list_by_user(
            user.id,
            document_type=document_type,
            indexing_status=indexing_status,
            account_id=account_id,
            limit=limit,
            offset=offset,
        )
        return FinancialDocumentListResponse(
            items=[serialize_document(row, include_chunks=False) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def get_document(
        self,
        user: User,
        document_id: uuid.UUID,
    ) -> FinancialDocumentResponse:
        """Fetch one processed FinancialDocument along with its ordered section chunks."""
        doc = await self.doc_repo.get_by_id_for_user(
            document_id,
            user.id,
            include_chunks=True,
        )
        if doc is None:
            raise NotFoundError("Financial document not found")
        return serialize_document(doc, include_chunks=True)

    async def promote_high_signal_records_batch(
        self,
        user: User,
        payload: RagBatchPromoteRequest,
    ) -> RagBatchPromoteResponse:
        """Selectively promote statements, bills, and invoices into indexed RAG documents."""
        high_signal_classes = (
            EmailClassification.STATEMENT,
            EmailClassification.BILL_REMINDER,
            EmailClassification.ORDER_RECEIPT,
            EmailClassification.OTHER,
        )
        records = await self.raw_record_repo.list_for_rag_promotion(
            user.id,
            classifications=high_signal_classes,
            limit=payload.limit,
        )
        promoted = 0
        unchanged = 0
        skipped_noise = 0
        embedded_chunks = 0
        docs: list[FinancialDocumentResponse] = []

        for rec in records:
            res = await self.ingest_raw_record(
                user,
                rec.id,
                auto_index=payload.auto_index,
            )
            if res.skipped:
                skipped_noise += 1
            elif res.unchanged:
                unchanged += 1
            else:
                promoted += 1
                embedded_chunks += res.embedded_chunks
                if res.document is not None:
                    docs.append(res.document)

        return RagBatchPromoteResponse(
            scanned=len(records),
            promoted=promoted,
            unchanged=unchanged,
            skipped_noise=skipped_noise,
            embedded_chunks=embedded_chunks,
            documents=docs,
        )

    async def list_email_attachments(
        self,
        user: User,
        *,
        processing_status: AttachmentProcessingStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> EmailAttachmentDocumentListResponse:
        """List synced email attachments owned by ``user`` for on-demand document indexing."""
        rows, total = await self.attachment_repo.list_with_record_by_user(
            user.id,
            processing_status=processing_status,
            limit=limit,
            offset=offset,
        )
        items = [
            EmailAttachmentDocumentItem(
                id=att.id,
                raw_financial_record_id=att.raw_financial_record_id,
                filename=att.filename,
                mime_type=att.mime_type,
                file_size=att.file_size,
                is_password_protected=att.is_password_protected,
                password_hint=att.password_hint,
                processing_status=att.processing_status.value,
                error_message=att.error_message,
                email_subject=att.raw_record.subject if att.raw_record else None,
                email_sender=(
                    (att.raw_record.sender_email or att.raw_record.sender)
                    if att.raw_record
                    else None
                ),
                email_classification=(
                    att.raw_record.classification.value if att.raw_record else None
                ),
                received_at=att.raw_record.received_at if att.raw_record else None,
                created_at=att.created_at,
            )
            for att in rows
        ]
        return EmailAttachmentDocumentListResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )

    async def ingest_email_attachment(
        self,
        user: User,
        attachment_id: uuid.UUID,
        payload: EmailAttachmentIngestRequest,
    ) -> FinancialDocumentIngestResponse:
        """Fetch an email attachment from Gmail in memory, extract clean text, and index it."""
        att: EmailAttachment | None = await self.attachment_repo.get_by_id_for_user(
            attachment_id,
            user.id,
            include_record=True,
        )
        if att is None:
            raise NotFoundError("Email attachment not found.")
        record = att.raw_record
        if (
            record is None
            or not record.connection_id
            or not record.gmail_message_id
            or not att.gmail_attachment_id
        ):
            raise DomainValidationError(
                "Attachment is missing its Gmail message pointer and cannot be fetched."
            )

        connection = await self.integration_service.get_connection(user, record.connection_id)
        access_token, _ = await self.integration_service.get_valid_access_token(connection)
        raw_bytes = await self.gmail_client.get_attachment(
            access_token,
            record.gmail_message_id,
            att.gmail_attachment_id,
        )

        is_pdf = (
            att.mime_type.lower() == "application/pdf"
            or att.filename.lower().endswith(".pdf")
        )
        is_text = att.mime_type.lower().startswith("text/") or att.filename.lower().endswith(
            (".txt", ".csv")
        )
        page_count: int | None = None
        if is_pdf:
            try:
                extracted_text, page_count = extract_pdf_text_in_memory(
                    raw_bytes,
                    password=payload.password,
                )
            except DomainValidationError as exc:
                err_text = str(exc)
                if "password" in err_text.lower():
                    att.is_password_protected = True
                    att.processing_status = AttachmentProcessingStatus.AWAITING_PASSWORD
                else:
                    att.processing_status = AttachmentProcessingStatus.FAILED
                att.error_message = err_text
                await self.session.commit()
                raise
            origin = DocumentSourceOrigin.STATEMENT_PDF
        elif is_text:
            try:
                extracted_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                extracted_text = raw_bytes.decode("latin-1", errors="ignore")
            origin = DocumentSourceOrigin.GMAIL_EMAIL
        else:
            raise DomainValidationError(
                f"Unsupported attachment type ({att.mime_type}). "
                "Only PDF and text/CSV are supported."
            )

        file_sha = hashlib.sha256(raw_bytes).hexdigest()
        title = (
            f"{att.filename}"
            if not record.subject
            else f"{record.subject} ({att.filename})"
        )[:255]
        text_req = TextDocumentIngestRequest(
            title=title,
            raw_text=extracted_text,
            source_ref=f"email_att:{att.id}",
            document_type=payload.document_type,
            source_origin=origin,
            document_date=record.received_at,
            account_id=payload.account_id,
            raw_financial_record_id=record.id,
            metadata={
                "file_name": att.filename,
                "email_attachment_id": str(att.id),
                "pdf_sha256": file_sha,
                "sender": record.sender_email or record.sender,
            },
            auto_index=payload.auto_index,
        )
        result = await self.ingest_text_document(
            user,
            text_req,
            page_count=page_count,
            classification_hint=record.classification.value,
        )
        att.content_hash = file_sha
        att.error_message = None
        att.processing_status = AttachmentProcessingStatus.PROCESSED
        await self.session.commit()
        return result

    async def download_email_attachment(
        self,
        user: User,
        attachment_id: uuid.UUID,
        *,
        password: str | None = None,
    ) -> tuple[bytes, str, str]:
        """Fetch an email attachment from Gmail in memory and optionally unlock encrypted PDF."""
        att: EmailAttachment | None = await self.attachment_repo.get_by_id_for_user(
            attachment_id,
            user.id,
            include_record=True,
        )
        if att is None:
            raise NotFoundError("Email attachment not found.")
        record = att.raw_record
        if (
            record is None
            or not record.connection_id
            or not record.gmail_message_id
            or not att.gmail_attachment_id
        ):
            raise DomainValidationError(
                "Attachment is missing its Gmail message pointer and cannot be opened."
            )

        connection = await self.integration_service.get_connection(user, record.connection_id)
        access_token, _ = await self.integration_service.get_valid_access_token(connection)
        raw_bytes = await self.gmail_client.get_attachment(
            access_token,
            record.gmail_message_id,
            att.gmail_attachment_id,
        )

        is_pdf = (
            att.mime_type.lower() == "application/pdf"
            or att.filename.lower().endswith(".pdf")
        )
        if is_pdf and password:
            try:
                reader = PdfReader(io.BytesIO(raw_bytes), strict=False)
                if reader.is_encrypted:
                    if reader.decrypt(password) == 0:
                        raise DomainValidationError("Invalid PDF password")
                    writer = PdfWriter()
                    for page in reader.pages:
                        writer.add_page(page)
                    out_buf = io.BytesIO()
                    writer.write(out_buf)
                    return out_buf.getvalue(), "application/pdf", att.filename
            except DomainValidationError:
                raise
            except PdfReadError as exc:
                raise DomainValidationError(f"Unable to open PDF: {exc}") from exc

        return raw_bytes, att.mime_type or "application/pdf", att.filename
