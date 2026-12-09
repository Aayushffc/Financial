"""Application service for Statement registration, upload deduplication, and reconciliation."""

import hashlib
import re
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainValidationError, ExternalServiceError, NotFoundError
from app.infra.gmail import GmailClient
from app.infra.llm import GroqLLMClient
from app.models.email_attachment import AttachmentProcessingStatus
from app.models.financial_account import AccountType, FinancialAccount
from app.models.financial_document import DocumentSourceOrigin, FinancialDocumentType
from app.models.statement import Statement, StatementProcessingStatus, StatementType
from app.models.user import User
from app.repositories.account_repository import FinancialAccountRepository
from app.repositories.email_attachment_repository import EmailAttachmentRepository
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.repositories.statement_repository import StatementRepository
from app.schemas.statement import (
    StatementAccountSummary,
    StatementCreate,
    StatementCreateResponse,
    StatementFromAttachmentRequest,
    StatementFromAttachmentResponse,
    StatementListResponse,
    StatementReconciliationResponse,
    StatementResponse,
    StatementUpdate,
)
from app.services.integration_service import IntegrationService


def compute_file_hash(content: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of raw statement bytes."""
    return hashlib.sha256(content).hexdigest()


def _serialize_statement(
    statement: Statement,
    *,
    account: FinancialAccount | None = None,
) -> StatementResponse:
    """Serialize a ``Statement`` ORM object without touching unloaded relationships."""
    resolved_account = account if account is not None else statement.account
    account_summary = (
        StatementAccountSummary.model_validate(resolved_account)
        if resolved_account is not None
        else None
    )
    return StatementResponse(
        id=statement.id,
        account_id=statement.account_id,
        statement_type=statement.statement_type,
        file_name=statement.file_name,
        file_hash=statement.file_hash,
        storage_location=statement.storage_location,
        statement_period_start=statement.statement_period_start,
        statement_period_end=statement.statement_period_end,
        opening_balance=statement.opening_balance,
        closing_balance=statement.closing_balance,
        total_debits=statement.total_debits,
        total_credits=statement.total_credits,
        due_date=statement.due_date,
        minimum_due=statement.minimum_due,
        processing_status=statement.processing_status,
        ingestion_job_id=statement.ingestion_job_id,
        created_at=statement.created_at,
        updated_at=statement.updated_at,
        account=account_summary,
    )


def _compute_expected_closing(
    *,
    statement_type: StatementType,
    opening: Decimal,
    debits: Decimal,
    credits: Decimal,
) -> Decimal:
    """Compute closing balance from opening, debits, and credits using ledger sign rules."""
    if statement_type == StatementType.CREDIT_CARD:
        # Card liability increases on debits (charges) and decreases on credits (payments/refunds).
        return opening + debits - credits
    # Bank asset increases on credits (deposits) and decreases on debits (withdrawals).
    return opening + credits - debits


class StatementService:
    """Manages statement documents, duplicate upload detection, and balance reconciliation."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        gmail_client: GmailClient | None = None,
        llm_client: GroqLLMClient | None = None,
    ) -> None:
        """Initialize the statement service with session-bound repositories."""
        self.session = session
        self.statement_repo = StatementRepository(session)
        self.account_repo = FinancialAccountRepository(session)
        self.job_repo = IngestionJobRepository(session)
        self.attachment_repo = EmailAttachmentRepository(session)
        self.integration_service = IntegrationService(session)
        self.gmail_client = gmail_client or GmailClient()
        self.llm_client = llm_client or GroqLLMClient()

    async def register_statement(
        self,
        user: User,
        payload: StatementCreate,
    ) -> StatementCreateResponse:
        """Register a statement document with account ownership and hash deduplication."""
        account = await self.account_repo.get_by_id_for_user(
            payload.account_id,
            user.id,
            include_card=False,
        )
        if account is None:
            raise NotFoundError("Financial account not found")

        if (
            payload.statement_type == StatementType.CREDIT_CARD
            and account.account_type != AccountType.CREDIT_CARD
        ):
            raise DomainValidationError(
                "credit_card statements must link to a credit_card account"
            )
        if (
            payload.statement_type == StatementType.BANK
            and account.account_type == AccountType.CREDIT_CARD
        ):
            raise DomainValidationError(
                "bank statements cannot be linked to a credit_card account"
            )

        if payload.ingestion_job_id is not None:
            job = await self.job_repo.get_by_id_for_user(payload.ingestion_job_id, user.id)
            if job is None:
                raise NotFoundError("Ingestion job not found")

        existing = await self.statement_repo.get_by_user_file_hash(user.id, payload.file_hash)
        if existing is not None:
            return StatementCreateResponse(
                statement=_serialize_statement(existing),
                duplicate_detected=True,
            )

        statement = Statement(
            user_id=user.id,
            account_id=account.id,
            statement_type=payload.statement_type,
            file_name=payload.file_name.strip(),
            file_hash=payload.file_hash,
            storage_location=payload.storage_location,
            statement_period_start=payload.statement_period_start,
            statement_period_end=payload.statement_period_end,
            opening_balance=payload.opening_balance,
            closing_balance=payload.closing_balance,
            total_debits=payload.total_debits,
            total_credits=payload.total_credits,
            due_date=payload.due_date,
            minimum_due=payload.minimum_due,
            processing_status=payload.processing_status,
            ingestion_job_id=payload.ingestion_job_id,
        )
        await self.statement_repo.add(statement)
        return StatementCreateResponse(
            statement=_serialize_statement(statement, account=account),
            duplicate_detected=False,
        )

    async def upload_statement(
        self,
        user: User,
        *,
        account_id: uuid.UUID,
        statement_type: StatementType,
        file_name: str,
        file_bytes: bytes,
        statement_period_start: date | None = None,
        statement_period_end: date | None = None,
        opening_balance: Decimal | None = None,
        closing_balance: Decimal | None = None,
    ) -> StatementCreateResponse:
        """Compute SHA-256 hash for uploaded bytes and register the Statement."""
        if not file_bytes:
            raise DomainValidationError("Uploaded statement file cannot be empty")
        file_hash = compute_file_hash(file_bytes)
        payload = StatementCreate(
            account_id=account_id,
            statement_type=statement_type,
            file_name=file_name,
            file_hash=file_hash,
            statement_period_start=statement_period_start,
            statement_period_end=statement_period_end,
            opening_balance=opening_balance,
            closing_balance=closing_balance,
        )
        return await self.register_statement(user, payload)

    async def list_statements(
        self,
        user: User,
        *,
        account_id: uuid.UUID | None = None,
        statement_type: StatementType | None = None,
        processing_status: StatementProcessingStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> StatementListResponse:
        """List statements owned by ``user`` with pagination."""
        rows, total = await self.statement_repo.list_by_user(
            user.id,
            account_id=account_id,
            statement_type=statement_type,
            processing_status=processing_status,
            limit=limit,
            offset=offset,
        )
        items = [_serialize_statement(row) for row in rows]
        return StatementListResponse(items=items, total=total, limit=limit, offset=offset)

    async def get_statement(
        self,
        user: User,
        statement_id: uuid.UUID,
    ) -> StatementResponse:
        """Fetch a single Statement owned by ``user``."""
        statement = await self.statement_repo.get_by_id_for_user(
            statement_id,
            user.id,
            include_account=True,
        )
        if statement is None:
            raise NotFoundError("Statement not found")
        return _serialize_statement(statement)

    async def update_statement(
        self,
        user: User,
        statement_id: uuid.UUID,
        payload: StatementUpdate,
    ) -> StatementResponse:
        """Update extracted statement metadata, balances, or processing status."""
        statement = await self.statement_repo.get_by_id_for_user(
            statement_id,
            user.id,
            include_account=True,
        )
        if statement is None:
            raise NotFoundError("Statement not found")

        updates = payload.model_dump(exclude_unset=True)
        if "ingestion_job_id" in updates and updates["ingestion_job_id"] is not None:
            job = await self.job_repo.get_by_id_for_user(updates["ingestion_job_id"], user.id)
            if job is None:
                raise NotFoundError("Ingestion job not found")

        for field_name in (
            "storage_location",
            "statement_period_start",
            "statement_period_end",
            "opening_balance",
            "closing_balance",
            "total_debits",
            "total_credits",
            "due_date",
            "minimum_due",
            "processing_status",
            "ingestion_job_id",
        ):
            if field_name in updates:
                setattr(statement, field_name, updates[field_name])

        if (
            statement.statement_period_start is not None
            and statement.statement_period_end is not None
            and statement.statement_period_end < statement.statement_period_start
        ):
            raise DomainValidationError(
                "statement_period_end must be on or after statement_period_start"
            )

        await self.statement_repo.flush()
        await self.statement_repo.refresh(statement, attribute_names=["updated_at"])
        return _serialize_statement(statement)

    async def reconcile_statement(
        self,
        user: User,
        statement_id: uuid.UUID,
    ) -> StatementReconciliationResponse:
        """Check extracted statement balances against canonical ledger transactions."""
        statement = await self.statement_repo.get_by_id_for_user(
            statement_id,
            user.id,
            include_account=False,
        )
        if statement is None:
            raise NotFoundError("Statement not found")

        expected_closing_from_totals: Decimal | None = None
        internal_discrepancy: Decimal | None = None
        if (
            statement.opening_balance is not None
            and statement.total_debits is not None
            and statement.total_credits is not None
        ):
            expected_closing_from_totals = _compute_expected_closing(
                statement_type=statement.statement_type,
                opening=statement.opening_balance,
                debits=statement.total_debits,
                credits=statement.total_credits,
            )
            if statement.closing_balance is not None:
                internal_discrepancy = expected_closing_from_totals - statement.closing_balance

        linked_debits, linked_credits, linked_count = (
            await self.statement_repo.sum_statement_linked_transactions(statement.id, user.id)
        )
        if linked_count > 0:
            ledger_debits, ledger_credits, ledger_count = (
                linked_debits,
                linked_credits,
                linked_count,
            )
            source_scope = "statement_linked"
        elif (
            statement.statement_period_start is not None
            and statement.statement_period_end is not None
        ):
            ledger_debits, ledger_credits, ledger_count = (
                await self.statement_repo.sum_account_period_transactions(
                    statement.account_id,
                    user.id,
                    period_start=statement.statement_period_start,
                    period_end=statement.statement_period_end,
                )
            )
            source_scope = "account_period"
        else:
            ledger_debits, ledger_credits, ledger_count = Decimal("0.00"), Decimal("0.00"), 0
            source_scope = "none"

        ledger_computed_closing: Decimal | None = None
        ledger_discrepancy: Decimal | None = None
        if statement.opening_balance is not None:
            ledger_computed_closing = _compute_expected_closing(
                statement_type=statement.statement_type,
                opening=statement.opening_balance,
                debits=ledger_debits,
                credits=ledger_credits,
            )
            if statement.closing_balance is not None:
                ledger_discrepancy = ledger_computed_closing - statement.closing_balance

        is_balanced = (
            ledger_discrepancy is not None
            and ledger_discrepancy == Decimal("0.00")
            and (internal_discrepancy is None or internal_discrepancy == Decimal("0.00"))
        )

        return StatementReconciliationResponse(
            statement_id=statement.id,
            statement_type=statement.statement_type,
            opening_balance=statement.opening_balance,
            closing_balance=statement.closing_balance,
            statement_debits=statement.total_debits,
            statement_credits=statement.total_credits,
            expected_closing_from_statement_totals=expected_closing_from_totals,
            statement_internal_discrepancy=internal_discrepancy,
            ledger_debits=ledger_debits,
            ledger_credits=ledger_credits,
            ledger_transaction_count=ledger_count,
            ledger_computed_closing=ledger_computed_closing,
            ledger_vs_closing_discrepancy=ledger_discrepancy,
            is_balanced=is_balanced,
            source_scope=source_scope,
        )

    async def import_from_email_attachment(
        self,
        user: User,
        attachment_id: uuid.UUID,
        payload: StatementFromAttachmentRequest,
    ) -> StatementFromAttachmentResponse:
        """Download a synced email PDF statement in memory, parse metadata, and save Statement."""
        account = await self.account_repo.get_by_id_for_user(
            payload.account_id,
            user.id,
            include_card=False,
        )
        if account is None:
            raise NotFoundError("Financial account not found")

        att = await self.attachment_repo.get_by_id_for_user(
            attachment_id,
            user.id,
            include_record=True,
        )
        if att is None:
            raise NotFoundError("Email attachment not found")

        record = att.raw_record
        if (
            record is None
            or not record.connection_id
            or not record.gmail_message_id
            or not att.gmail_attachment_id
        ):
            raise DomainValidationError(
                "Attachment is missing its Gmail message reference and cannot be downloaded."
            )

        connection = await self.integration_service.get_connection(user, record.connection_id)
        access_token, _ = await self.integration_service.get_valid_access_token(connection)
        raw_bytes = await self.gmail_client.get_attachment(
            access_token,
            record.gmail_message_id,
            att.gmail_attachment_id,
        )

        from app.modules.rag.document_service import (
            DocumentIntelligenceService,
            extract_pdf_text_in_memory,
        )
        from app.modules.rag.embedding_service import DocumentEmbeddingService
        from app.modules.rag.schemas import TextDocumentIngestRequest

        is_pdf = (
            att.mime_type.lower() == "application/pdf"
            or att.filename.lower().endswith(".pdf")
        )
        if not is_pdf:
            raise DomainValidationError("Only PDF statement attachments can be parsed.")

        try:
            extracted_text, page_count = extract_pdf_text_in_memory(
                raw_bytes,
                password=payload.password,
            )
        except DomainValidationError as exc:
            err_msg = str(exc)
            att.is_password_protected = "password" in err_msg.lower()
            att.processing_status = (
                AttachmentProcessingStatus.AWAITING_PASSWORD
                if att.is_password_protected
                else AttachmentProcessingStatus.FAILED
            )
            att.error_message = err_msg
            await self.session.commit()
            raise

        stmt_type = (
            StatementType.CREDIT_CARD
            if account.account_type == AccountType.CREDIT_CARD
            else StatementType.BANK
        )
        parsed = _extract_statement_fields_deterministic(extracted_text)
        parsed_by = "deterministic"

        if payload.use_llm and self.llm_client.is_configured:
            try:
                llm_parsed = await self._extract_statement_fields_llm(
                    extracted_text,
                    statement_type=stmt_type.value,
                )
                for key, val in llm_parsed.items():
                    if parsed.get(key) is None and val is not None:
                        parsed[key] = val
                parsed_by = "hybrid_groq"
            except ExternalServiceError:
                pass

        file_hash = compute_file_hash(raw_bytes)
        period_start: date | None = parsed.get("statement_period_start")  # type: ignore[assignment]
        period_end: date | None = parsed.get("statement_period_end")  # type: ignore[assignment]
        if period_start is not None and period_end is not None and period_end < period_start:
            period_start, period_end = None, None

        create_req = StatementCreate(
            account_id=account.id,
            statement_type=stmt_type,
            file_name=att.filename,
            file_hash=file_hash,
            statement_period_start=period_start,
            statement_period_end=period_end,
            opening_balance=parsed.get("opening_balance"),  # type: ignore[arg-type]
            closing_balance=parsed.get("closing_balance"),  # type: ignore[arg-type]
            total_debits=parsed.get("total_debits"),  # type: ignore[arg-type]
            total_credits=parsed.get("total_credits"),  # type: ignore[arg-type]
            due_date=parsed.get("due_date"),  # type: ignore[arg-type]
            minimum_due=parsed.get("minimum_due"),  # type: ignore[arg-type]
            processing_status=StatementProcessingStatus.COMPLETED,
        )
        reg_res = await self.register_statement(user, create_req)

        rag_doc_id: uuid.UUID | None = None
        embedded_chunks = 0
        if payload.auto_index_rag:
            emb_svc = DocumentEmbeddingService(self.session)
            doc_svc = DocumentIntelligenceService(
                self.session,
                embedding_service=emb_svc,
                gmail_client=self.gmail_client,
            )
            doc_type = (
                FinancialDocumentType.CREDIT_CARD_STATEMENT
                if stmt_type == StatementType.CREDIT_CARD
                else FinancialDocumentType.BANK_STATEMENT
            )
            title = (
                f"{record.subject} ({att.filename})" if record.subject else att.filename
            )[:255]
            doc_res = await doc_svc.ingest_text_document(
                user,
                TextDocumentIngestRequest(
                    title=title,
                    raw_text=extracted_text,
                    source_ref=f"email_att:{att.id}",
                    document_type=doc_type,
                    source_origin=DocumentSourceOrigin.STATEMENT_PDF,
                    document_date=record.received_at,
                    account_id=account.id,
                    statement_id=reg_res.statement.id,
                    raw_financial_record_id=record.id,
                    metadata={
                        "file_name": att.filename,
                        "email_attachment_id": str(att.id),
                        "pdf_sha256": file_hash,
                    },
                    auto_index=True,
                ),
                page_count=page_count,
                classification_hint=record.classification.value,
            )
            if doc_res.document is not None:
                rag_doc_id = doc_res.document.id
            embedded_chunks = doc_res.embedded_chunks

        att.content_hash = file_hash
        att.error_message = None
        att.processing_status = AttachmentProcessingStatus.PROCESSED
        await self.session.commit()

        return StatementFromAttachmentResponse(
            statement=reg_res.statement,
            duplicate_detected=reg_res.duplicate_detected,
            parsed_by=parsed_by,
            rag_document_id=rag_doc_id,
            embedded_chunks=embedded_chunks,
        )

    async def _extract_statement_fields_llm(
        self,
        text: str,
        *,
        statement_type: str,
    ) -> dict[str, object]:
        snippet = text[:6000]
        system_prompt = (
            f"Extract key summary fields from this {statement_type} statement text. "
            "Return JSON with nullable keys: statement_period_start (YYYY-MM-DD), "
            "statement_period_end (YYYY-MM-DD), opening_balance (number), closing_balance "
            "(number, for credit cards use total amount due / statement balance), "
            "total_debits (number >= 0), total_credits (number >= 0), due_date (YYYY-MM-DD), "
            "minimum_due (number >= 0)."
        )
        raw = await self.llm_client.complete_json(
            system_prompt=system_prompt,
            user_prompt=snippet,
        )
        return {
            "statement_period_start": _safe_date(raw.get("statement_period_start")),
            "statement_period_end": _safe_date(raw.get("statement_period_end")),
            "opening_balance": _safe_decimal(raw.get("opening_balance"), allow_negative=True),
            "closing_balance": _safe_decimal(raw.get("closing_balance"), allow_negative=True),
            "total_debits": _safe_decimal(raw.get("total_debits"), allow_negative=False),
            "total_credits": _safe_decimal(raw.get("total_credits"), allow_negative=False),
            "due_date": _safe_date(raw.get("due_date")),
            "minimum_due": _safe_decimal(raw.get("minimum_due"), allow_negative=False),
        }


_STMT_OPENING_RE = re.compile(
    r"(?:opening|previous)\s+balance[:\s-]*(?:rs\.?|inr|₹)?\s*(-?[\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_STMT_CLOSING_RE = re.compile(
    r"(?:closing\s+balance|total\s+(?:amount\s+)?due)[:\s-]*(?:rs\.?|inr|₹)?\s*"
    r"(-?[\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_STMT_MIN_DUE_RE = re.compile(
    r"(?:minimum\s+(?:amount\s+)?due)[:\s-]*(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_STMT_DUE_DATE_RE = re.compile(
    r"(?:payment\s+due\s+date|due\s+date)[:\s-]*"
    r"(\d{1,2}[-/ ]\w{3,9}[-/ ]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",
    re.IGNORECASE,
)


def _safe_decimal(val: object, *, allow_negative: bool) -> Decimal | None:
    if val is None or val == "":
        return None
    cleaned = str(val).replace(",", "").strip()
    try:
        dec = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    if not allow_negative and dec < Decimal("0"):
        return None
    return dec.quantize(Decimal("0.01"))


def _safe_date(val: object) -> date | None:
    if not isinstance(val, str) or not val.strip():
        return None
    raw = re.sub(r"\s+", " ", val.strip())
    for fmt in (
        "%Y-%m-%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%d-%b-%Y",
        "%d %b %Y",
        "%d %B %Y",
        "%d-%m-%y",
        "%d/%m/%y",
    ):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _extract_statement_fields_deterministic(text: str) -> dict[str, object]:
    m_open = _STMT_OPENING_RE.search(text)
    m_close = _STMT_CLOSING_RE.search(text)
    m_min = _STMT_MIN_DUE_RE.search(text)
    m_due = _STMT_DUE_DATE_RE.search(text)
    return {
        "statement_period_start": None,
        "statement_period_end": None,
        "opening_balance": _safe_decimal(m_open.group(1) if m_open else None, allow_negative=True),
        "closing_balance": _safe_decimal(
            m_close.group(1) if m_close else None, allow_negative=True
        ),
        "total_debits": None,
        "total_credits": None,
        "due_date": _safe_date(m_due.group(1) if m_due else None),
        "minimum_due": _safe_decimal(m_min.group(1) if m_min else None, allow_negative=False),
    }
