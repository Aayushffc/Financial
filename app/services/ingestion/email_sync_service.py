"""Gmail email synchronization service with job checkpoints, redaction, and recovery."""

import asyncio
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    AppError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    UnauthorizedError,
)
from app.infra.gmail import (
    GmailClient,
    GmailHistoryExpiredError,
    GoogleOAuthClient,
    parse_gmail_message,
)
from app.infra.llm import GroqLLMClient
from app.models.email_attachment import AttachmentProcessingStatus, EmailAttachment
from app.models.email_sync import EmailSync
from app.models.financial_connection import ConnectionProvider
from app.models.ingestion_job import IngestionJob, IngestionJobStatus, IngestionJobType
from app.models.raw_financial_record import (
    EmailClassification,
    RawFinancialRecord,
    RawSourceType,
    RecordProcessingStatus,
)
from app.models.user import User
from app.repositories import (
    EmailAttachmentRepository,
    EmailSyncRepository,
    IngestionJobRepository,
    RawFinancialRecordRepository,
)
from app.services.ingestion.attachment_inspector import (
    AttachmentInspectionResult,
    compute_sha256,
    extract_password_hint,
    inspect_attachment_bytes,
)
from app.services.ingestion.email_classification_service import EmailClassificationService
from app.services.ingestion.transaction_extraction_service import TransactionExtractionService
from app.services.integration_service import IntegrationService

logger = logging.getLogger("app.ingestion.sync")

_SAFE_HEADER_ALLOWLIST = frozenset({"from", "to", "subject", "date", "message-id"})
_LONG_DIGIT_SPAN_RE = re.compile(r"\b(?:\d[ -]?){11,18}\d\b")
_PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")


def build_default_financial_query(
    *,
    lookback_days: int | None = None,
    query_groups: Sequence[str] | None = None,
) -> str:
    """Build a configurable Gmail search query combining integer lookback days and term groups."""
    effective_days = (
        lookback_days if lookback_days is not None else settings.GMAIL_INITIAL_SYNC_LOOKBACK_DAYS
    )
    raw_groups = (
        query_groups if query_groups is not None else settings.GMAIL_FINANCIAL_QUERY_GROUPS
    )
    groups = [g.strip() for g in raw_groups if g.strip()]
    parts: list[str] = []
    if effective_days > 0:
        parts.append(f"newer_than:{effective_days}d")
    if groups:
        parts.append(f"({' OR '.join(groups)})")
    return " ".join(parts)


def redact_sensitive_content(text: str) -> str:
    """Mask long card/account digit sequences (preserving last 4 digits) and PAN strings."""
    if not text:
        return text

    def _mask_digits(match: re.Match[str]) -> str:
        digits_only = re.sub(r"\D", "", match.group(0))
        if len(digits_only) < 12:
            return match.group(0)
        return f"XXXX{digits_only[-4:]}"

    masked = _LONG_DIGIT_SPAN_RE.sub(_mask_digits, text)
    return _PAN_RE.sub("[REDACTED_PAN]", masked)


def filter_safe_headers(raw_headers: dict[str, str]) -> dict[str, str]:
    """Retain only minimal allowlisted email headers for debugging and audit."""
    return {
        key: value
        for key, value in raw_headers.items()
        if key.lower() in _SAFE_HEADER_ALLOWLIST
    }


def compute_record_content_hash(
    *,
    sender: str,
    subject: str,
    received_at: datetime,
    raw_content: str,
) -> str:
    """Compute canonical SHA-256 hash for a raw financial email record."""
    normalized = f"{sender}\n{subject}\n{received_at.isoformat()}\n{raw_content}"
    return compute_sha256(normalized.encode("utf-8"))


@dataclass(slots=True)
class GmailSyncResult:
    """Summary and persisted records produced by a Gmail sync job."""

    job_id: uuid.UUID
    job_status: IngestionJobStatus
    job_type: IngestionJobType
    connection_id: uuid.UUID
    sync_mode: str
    search_query: str | None
    fetched_count: int
    skipped_existing_count: int
    classified_count: int
    extracted_count: int
    ignored_count: int
    failed_count: int
    sync_cursor: str | None
    records: list[RawFinancialRecord]


class EmailSyncService:
    """Coordinates Gmail sync jobs, page checkpoints, raw persistence, and recovery."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        oauth_client: GoogleOAuthClient | None = None,
        gmail_client: GmailClient | None = None,
        llm_client: GroqLLMClient | None = None,
    ) -> None:
        self.session = session
        self.gmail_client = gmail_client or GmailClient()
        self.integration_service = IntegrationService(
            session,
            oauth_client=oauth_client,
            gmail_client=self.gmail_client,
        )
        self.sync_repo = EmailSyncRepository(session)
        self.job_repo = IngestionJobRepository(session)
        self.record_repo = RawFinancialRecordRepository(session)
        self.attachment_repo = EmailAttachmentRepository(session)
        self.classifier = EmailClassificationService(session)
        self.extractor = TransactionExtractionService(session, llm_client=llm_client)

    async def enqueue_gmail_backfill(
        self,
        user: User,
        *,
        connection_id: uuid.UUID,
        query: str | None = None,
        lookback_days: int = 365,
        use_default_query: bool = True,
        auto_process: bool = True,
        use_llm_fallback: bool = False,
    ) -> IngestionJob:
        """Create a durable full-history sync job for the database-backed worker."""
        connection = await self.integration_service.get_connection(user, connection_id)
        if connection.provider != ConnectionProvider.GMAIL:
            raise BadRequestError("Email sync is only supported for Gmail connections.")

        active_job = await self.job_repo.get_active_for_connection(connection.id)
        if active_job is not None:
            raise ConflictError(
                "A Gmail sync job is already pending, running, or scheduled to retry."
            )

        sync_state = await self.sync_repo.get_or_create_for_connection(
            user_id=user.id,
            connection_id=connection.id,
            initial_sync_lookback_days=lookback_days,
            initial_history_id=connection.sync_cursor,
        )
        sync_state.initial_sync_lookback_days = lookback_days

        search_query = (
            query
            if query is not None
            else (
                build_default_financial_query(lookback_days=lookback_days)
                if use_default_query
                else None
            )
        )
        job = await self.job_repo.create_job(
            user_id=user.id,
            connection_id=connection.id,
            email_sync_id=sync_state.id,
            job_type=(
                IngestionJobType.INITIAL_SYNC
                if sync_state.initial_sync_completed_at is None
                else IngestionJobType.MANUAL_SYNC
            ),
            search_query=search_query,
            cursor_before=sync_state.last_history_id or connection.sync_cursor,
        )
        job.use_default_query = use_default_query
        job.auto_process = auto_process
        job.use_llm_fallback = use_llm_fallback
        await self.session.commit()
        await self.session.refresh(job)
        return job

    async def sync_gmail_messages(
        self,
        user: User,
        *,
        connection_id: uuid.UUID,
        query: str | None = None,
        lookback_days: int | None = None,
        use_default_query: bool = True,
        max_messages: int | None = 50,
        full_sync: bool = False,
        auto_process: bool = True,
        use_llm_fallback: bool = False,
        resume_job: IngestionJob | None = None,
        collect_records: bool = True,
    ) -> GmailSyncResult:
        """Execute a Gmail sync job with job-owned page checkpoints and durable raw persistence."""
        connection = await self.integration_service.get_connection(user, connection_id)
        if connection.provider != ConnectionProvider.GMAIL:
            raise BadRequestError("Email sync is only supported for Gmail connections.")

        sync_state = await self.sync_repo.get_or_create_for_connection(
            user_id=user.id,
            connection_id=connection.id,
            initial_sync_lookback_days=(
                lookback_days
                if lookback_days is not None
                else settings.GMAIL_INITIAL_SYNC_LOOKBACK_DAYS
            ),
            initial_history_id=connection.sync_cursor,
        )
        if lookback_days is not None:
            sync_state.initial_sync_lookback_days = lookback_days

        list_query = (
            query
            if query is not None
            else (
                build_default_financial_query(lookback_days=sync_state.initial_sync_lookback_days)
                if use_default_query
                else None
            )
        )

        # Resume interrupted initial/full sync checkpoint if caller didn't pass an explicit job.
        if resume_job is None and not full_sync and query is None:
            resumable = await self.job_repo.get_latest_resumable_job(connection.id)
            if resumable is not None:
                resume_job = resumable

        active_checkpoint = resume_job.page_token_checkpoint if resume_job is not None else None
        use_history = (
            not full_sync
            and query is None
            and active_checkpoint is None
            and sync_state.initial_sync_completed_at is not None
            and (sync_state.last_history_id or connection.sync_cursor) is not None
        )

        if resume_job is not None:
            job = resume_job
            if job.status in {IngestionJobStatus.FAILED, IngestionJobStatus.PARTIAL_SUCCESS}:
                job.retry_count += 1
        else:
            job_type = (
                IngestionJobType.INCREMENTAL_SYNC
                if use_history
                else (
                    IngestionJobType.INITIAL_SYNC
                    if sync_state.initial_sync_completed_at is None
                    else IngestionJobType.MANUAL_SYNC
                )
            )
            job = await self.job_repo.create_job(
                user_id=user.id,
                connection_id=connection.id,
                email_sync_id=sync_state.id,
                job_type=job_type,
                search_query=None if use_history else list_query,
                cursor_before=sync_state.last_history_id or connection.sync_cursor,
                page_token_checkpoint=None,
            )

        job.use_default_query = use_default_query
        job.auto_process = auto_process
        job.use_llm_fallback = use_llm_fallback
        await self.job_repo.mark_running(job)
        await self.session.commit()
        job_id = job.id
        user_id = user.id
        connection_id = connection.id
        starting_processed_count = job.messages_processed

        access_token, _ = await self.integration_service.get_valid_access_token(connection)

        persisted: list[RawFinancialRecord] = []
        skipped_existing_count = 0
        classified_count = 0
        extracted_count = 0
        ignored_count = 0
        failed_count = 0
        applied_query: str | None = None
        sync_mode = "incremental_history" if use_history else "full_list"
        highest_history = sync_state.last_history_id or connection.sync_cursor

        try:
            if use_history:
                start_history_id = sync_state.last_history_id or connection.sync_cursor or ""
                try:
                    (
                        persisted,
                        skipped_existing_count,
                        classified_count,
                        extracted_count,
                        ignored_count,
                        failed_count,
                        highest_history,
                    ) = await self._sync_by_history_pages(
                        user=user,
                        connection_id=connection.id,
                        sync_state=sync_state,
                        job=job,
                        access_token=access_token,
                        start_history_id=start_history_id,
                        max_messages=max_messages,
                        auto_process=auto_process,
                        use_llm_fallback=use_llm_fallback,
                        collect_records=collect_records,
                    )
                except UnauthorizedError:
                    access_token, _ = await self.integration_service.get_valid_access_token(
                        connection,
                        force_refresh=True,
                    )
                    (
                        persisted,
                        skipped_existing_count,
                        classified_count,
                        extracted_count,
                        ignored_count,
                        failed_count,
                        highest_history,
                    ) = await self._sync_by_history_pages(
                        user=user,
                        connection_id=connection.id,
                        sync_state=sync_state,
                        job=job,
                        access_token=access_token,
                        start_history_id=start_history_id,
                        max_messages=max_messages,
                        auto_process=auto_process,
                        use_llm_fallback=use_llm_fallback,
                        collect_records=collect_records,
                    )
                except GmailHistoryExpiredError:
                    logger.info(
                        "Gmail history cursor %s expired; falling back to list sync.",
                        start_history_id,
                    )
                    use_history = False

            if not use_history:
                sync_mode = "full_list"
                applied_query = list_query
                job.search_query = applied_query
                try:
                    (
                        persisted,
                        skipped_existing_count,
                        classified_count,
                        extracted_count,
                        ignored_count,
                        failed_count,
                        highest_history,
                    ) = await self._sync_by_list_pages(
                        user=user,
                        connection_id=connection.id,
                        sync_state=sync_state,
                        job=job,
                        access_token=access_token,
                        list_query=applied_query,
                        max_messages=max_messages,
                        auto_process=auto_process,
                        use_llm_fallback=use_llm_fallback,
                        collect_records=collect_records,
                    )
                except UnauthorizedError:
                    access_token, _ = await self.integration_service.get_valid_access_token(
                        connection,
                        force_refresh=True,
                    )
                    (
                        persisted,
                        skipped_existing_count,
                        classified_count,
                        extracted_count,
                        ignored_count,
                        failed_count,
                        highest_history,
                    ) = await self._sync_by_list_pages(
                        user=user,
                        connection_id=connection.id,
                        sync_state=sync_state,
                        job=job,
                        access_token=access_token,
                        list_query=applied_query,
                        max_messages=max_messages,
                        auto_process=auto_process,
                        use_llm_fallback=use_llm_fallback,
                        collect_records=collect_records,
                    )

            if highest_history is None:
                profile = await self.gmail_client.get_profile(access_token)
                highest_history = profile.history_id

            completed_at = datetime.now(UTC)
            await self.sync_repo.mark_completed(
                sync_state,
                synced_at=completed_at,
                last_history_id=highest_history,
                sync_query=applied_query,
                mark_initial_completed=not use_history,
            )
            connection.last_synced_at = completed_at
            if highest_history is not None:
                connection.sync_cursor = highest_history
            connection.last_error = None

            await self.job_repo.mark_completed(
                job,
                cursor_after=highest_history,
                partial=failed_count > 0,
            )
            for record in persisted:
                await self.record_repo.refresh(record, attribute_names=["updated_at"])
            await self.session.commit()
        except Exception as exc:
            await self.session.rollback()
            error_code = exc.error_code if isinstance(exc, AppError) else "sync_error"
            error_details = exc.details if isinstance(exc, AppError) else None
            failed_job = await self.job_repo.get_by_id_for_user(job_id, user_id)
            if failed_job is not None:
                await self.job_repo.mark_failed(
                    failed_job,
                    error_code=error_code,
                    error_message=str(exc),
                    error_details=error_details if isinstance(error_details, dict) else None,
                )
            refreshed_conn = await self.integration_service.connection_repo.get_by_id_for_user(
                connection_id,
                user_id,
            )
            if refreshed_conn is not None:
                refreshed_conn.last_error = str(exc)
            await self.session.commit()
            raise

        return GmailSyncResult(
            job_id=job.id,
            job_status=job.status,
            job_type=job.job_type,
            connection_id=connection.id,
            sync_mode=sync_mode,
            search_query=applied_query,
            fetched_count=job.messages_processed - starting_processed_count,
            skipped_existing_count=skipped_existing_count,
            classified_count=classified_count,
            extracted_count=extracted_count,
            ignored_count=ignored_count,
            failed_count=failed_count,
            sync_cursor=sync_state.last_history_id,
            records=persisted,
        )

    async def _sync_by_history_pages(
        self,
        *,
        user: User,
        connection_id: uuid.UUID,
        sync_state: EmailSync,
        job: IngestionJob,
        access_token: str,
        start_history_id: str,
        max_messages: int | None,
        auto_process: bool,
        use_llm_fallback: bool,
        collect_records: bool,
    ) -> tuple[list[RawFinancialRecord], int, int, int, int, int, str | None]:
        persisted: list[RawFinancialRecord] = []
        seen_ids: set[str] = set()
        page_token: str | None = job.page_token_checkpoint
        highest_history = sync_state.last_history_id
        total_skipped = 0
        total_classified = 0
        total_extracted = 0
        total_ignored = 0
        total_failed = 0
        processed_count = 0

        while max_messages is None or processed_count < max_messages:
            batch_limit = (
                100 if max_messages is None else min(100, max_messages - processed_count)
            )
            ids, next_page, page_history = await self.gmail_client.list_history_message_ids(
                access_token,
                start_history_id=start_history_id,
                max_results=batch_limit,
                page_token=page_token,
            )
            highest_history = latest_history_from_strings(highest_history, page_history)
            unique_page_ids = [mid for mid in ids if mid not in seen_ids]
            seen_ids.update(unique_page_ids)

            (
                page_records,
                page_skipped,
                page_cls,
                page_ext,
                page_ign,
                page_fail,
                page_hist,
            ) = await self._ingest_message_page(
                user=user,
                connection_id=connection_id,
                job=job,
                access_token=access_token,
                page_ids=unique_page_ids,
                auto_process=auto_process,
                use_llm_fallback=use_llm_fallback,
            )
            highest_history = latest_history_from_strings(highest_history, page_hist)
            if collect_records:
                persisted.extend(page_records)
            processed_count += len(page_records)
            total_skipped += page_skipped
            total_classified += page_cls
            total_extracted += page_ext
            total_ignored += page_ign
            total_failed += page_fail

            page_token = next_page
            await self.job_repo.update_progress(
                job,
                discovered_delta=len(unique_page_ids),
                processed_delta=len(page_records),
                skipped_delta=page_skipped,
                failed_delta=page_fail,
                page_token_checkpoint=page_token,
                cursor_after=highest_history,
            )
            await self.session.commit()

            if not page_token:
                break
            if max_messages is None:
                await asyncio.sleep(0.25)

        return (
            persisted,
            total_skipped,
            total_classified,
            total_extracted,
            total_ignored,
            total_failed,
            highest_history,
        )

    async def _sync_by_list_pages(
        self,
        *,
        user: User,
        connection_id: uuid.UUID,
        sync_state: EmailSync,
        job: IngestionJob,
        access_token: str,
        list_query: str | None,
        max_messages: int | None,
        auto_process: bool,
        use_llm_fallback: bool,
        collect_records: bool,
    ) -> tuple[list[RawFinancialRecord], int, int, int, int, int, str | None]:
        persisted: list[RawFinancialRecord] = []
        seen_ids: set[str] = set()
        page_token: str | None = job.page_token_checkpoint
        highest_history = sync_state.last_history_id
        total_skipped = 0
        total_classified = 0
        total_extracted = 0
        total_ignored = 0
        total_failed = 0
        processed_count = 0

        while max_messages is None or processed_count < max_messages:
            batch_limit = (
                100 if max_messages is None else min(100, max_messages - processed_count)
            )
            ids, next_page = await self.gmail_client.list_message_ids(
                access_token,
                query=list_query,
                max_results=batch_limit,
                page_token=page_token,
            )
            unique_page_ids = [mid for mid in ids if mid not in seen_ids]
            seen_ids.update(unique_page_ids)

            (
                page_records,
                page_skipped,
                page_cls,
                page_ext,
                page_ign,
                page_fail,
                page_hist,
            ) = await self._ingest_message_page(
                user=user,
                connection_id=connection_id,
                job=job,
                access_token=access_token,
                page_ids=unique_page_ids,
                auto_process=auto_process,
                use_llm_fallback=use_llm_fallback,
            )
            highest_history = latest_history_from_strings(highest_history, page_hist)
            if collect_records:
                persisted.extend(page_records)
            processed_count += len(page_records)
            total_skipped += page_skipped
            total_classified += page_cls
            total_extracted += page_ext
            total_ignored += page_ign
            total_failed += page_fail

            page_token = next_page
            await self.job_repo.update_progress(
                job,
                discovered_delta=len(unique_page_ids),
                processed_delta=len(page_records),
                skipped_delta=page_skipped,
                failed_delta=page_fail,
                page_token_checkpoint=page_token,
                cursor_after=highest_history,
            )
            await self.session.commit()

            if not page_token:
                break
            if max_messages is None:
                await asyncio.sleep(0.25)

        return (
            persisted,
            total_skipped,
            total_classified,
            total_extracted,
            total_ignored,
            total_failed,
            highest_history,
        )

    async def _ingest_message_page(
        self,
        *,
        user: User,
        connection_id: uuid.UUID,
        job: IngestionJob,
        access_token: str,
        page_ids: Sequence[str],
        auto_process: bool,
        use_llm_fallback: bool,
    ) -> tuple[list[RawFinancialRecord], int, int, int, int, int, str | None]:
        existing_ids = await self.record_repo.get_existing_source_ids(
            connection_id,
            source_type=RawSourceType.GMAIL,
            source_record_ids=page_ids,
        )
        new_ids = [mid for mid in page_ids if mid not in existing_ids]
        skipped_count = len(page_ids) - len(new_ids)

        raw_messages = await self.gmail_client.get_messages_batch(access_token, new_ids)

        persisted: list[RawFinancialRecord] = []
        highest_history: str | None = None
        classified_count = 0
        extracted_count = 0
        ignored_count = 0
        failed_count = 0

        for raw in raw_messages:
            parsed = parse_gmail_message(raw)
            if not parsed.gmail_message_id:
                continue
            highest_history = latest_history_from_strings(highest_history, parsed.history_id)
            redacted_body = redact_sensitive_content(parsed.body_text)
            redacted_snippet = redact_sensitive_content(parsed.snippet)
            content_hash = compute_record_content_hash(
                sender=parsed.sender,
                subject=parsed.subject,
                received_at=parsed.received_at,
                raw_content=redacted_body,
            )
            generic_hint = extract_password_hint(redacted_body)
            retention_days = settings.RAW_RECORD_RETENTION_DAYS
            retained_until = (
                parsed.received_at + timedelta(days=retention_days)
                if retention_days > 0
                else None
            )

            attachments: list[EmailAttachment] = []
            for att in parsed.attachments:
                is_pdf_or_zip = att.filename.lower().endswith((".pdf", ".zip")) or any(
                    tok in att.mime_type.lower() for tok in ("pdf", "zip")
                )
                attachments.append(
                    EmailAttachment(
                        user_id=user.id,
                        gmail_attachment_id=att.attachment_id,
                        filename=att.filename[:255],
                        mime_type=att.mime_type[:128],
                        file_size=att.size,
                        content_hash=None,
                        storage_location=None,
                        is_password_protected=False,
                        password_hint=generic_hint if is_pdf_or_zip else None,
                        processing_status=AttachmentProcessingStatus.PENDING,
                    )
                )

            record = RawFinancialRecord(
                user_id=user.id,
                connection_id=connection_id,
                ingestion_job_id=job.id,
                source_type=RawSourceType.GMAIL,
                source_record_id=parsed.gmail_message_id,
                gmail_message_id=parsed.gmail_message_id,
                gmail_thread_id=parsed.gmail_thread_id,
                history_id=parsed.history_id,
                sender=parsed.sender[:320],
                sender_email=parsed.sender_email[:320] if parsed.sender_email else None,
                subject=parsed.subject[:500],
                received_at=parsed.received_at,
                snippet=redacted_snippet,
                raw_content=redacted_body,
                raw_headers=filter_safe_headers(parsed.raw_headers),
                label_ids=parsed.label_ids,
                content_hash=content_hash,
                is_redacted=True,
                retained_until=retained_until,
                classification=EmailClassification.UNCLASSIFIED,
                processing_status=RecordProcessingStatus.FETCHED,
                retry_count=0,
                attachments=attachments,
            )
            await self.record_repo.add(record)
            persisted.append(record)

            if auto_process:
                self.classifier.classify_record(record)
                if record.processing_status == RecordProcessingStatus.IGNORED:
                    ignored_count += 1
                    continue
                classified_count += 1
                try:
                    await self.extractor.extract_for_record(
                        record,
                        use_llm_fallback=use_llm_fallback,
                    )
                    if record.processing_status == RecordProcessingStatus.EXTRACTED:
                        extracted_count += 1
                except Exception as exc:
                    record.processing_status = RecordProcessingStatus.FAILED
                    record.retry_count += 1
                    record.error_message = str(exc)
                    failed_count += 1
                    logger.warning(
                        "Extraction failed for message %s: %s",
                        record.gmail_message_id,
                        exc,
                    )

        return (
            persisted,
            skipped_count,
            classified_count,
            extracted_count,
            ignored_count,
            failed_count,
            highest_history,
        )

    async def retry_ingestion_job(
        self,
        user: User,
        job_id: uuid.UUID,
        *,
        max_messages: int = 50,
        auto_process: bool = True,
        use_llm_fallback: bool = False,
    ) -> GmailSyncResult:
        """Resume a failed or partial ingestion job from its saved checkpoint."""
        job = await self.job_repo.get_by_id_for_user(job_id, user.id)
        if job is None:
            raise NotFoundError("Ingestion job not found.")
        if job.status not in {IngestionJobStatus.FAILED, IngestionJobStatus.PARTIAL_SUCCESS}:
            raise BadRequestError("Only failed or partial_success jobs can be retried.")
        if job.connection_id is None:
            raise BadRequestError("Ingestion job has no associated connection to resume.")

        # max_retries limits automatic retries for one attempt sequence. An
        # explicit user retry starts a fresh sequence after the underlying issue
        # has been addressed, including when automatic retries were exhausted.
        job.retry_count = 0
        job.next_retry_at = None
        job.error_code = None
        job.error_message = None
        job.error_details = None

        if job.page_token_checkpoint is not None or job.status == IngestionJobStatus.FAILED:
            return await self.sync_gmail_messages(
                user,
                connection_id=job.connection_id,
                query=job.search_query,
                use_default_query=job.search_query is None,
                max_messages=max_messages,
                full_sync=job.job_type
                in {IngestionJobType.INITIAL_SYNC, IngestionJobType.MANUAL_SYNC},
                auto_process=auto_process,
                use_llm_fallback=use_llm_fallback,
                resume_job=job,
            )

        job.retry_count += 1
        await self.job_repo.mark_running(job)
        retried = await self.extractor.retry_failed_records(
            user.id,
            connection_id=job.connection_id,
            use_llm_fallback=use_llm_fallback,
        )
        failed_remaining = sum(
            1 for r in retried if r.processing_status == RecordProcessingStatus.FAILED
        )
        await self.job_repo.mark_completed(job, partial=failed_remaining > 0)
        await self.session.commit()

        return GmailSyncResult(
            job_id=job.id,
            job_status=job.status,
            job_type=job.job_type,
            connection_id=job.connection_id,
            sync_mode="retry_failed_records",
            search_query=job.search_query,
            fetched_count=0,
            skipped_existing_count=0,
            classified_count=0,
            extracted_count=len(retried) - failed_remaining,
            ignored_count=0,
            failed_count=failed_remaining,
            sync_cursor=job.cursor_after,
            records=retried,
        )

    async def get_sync_state(
        self,
        user: User,
        connection_id: uuid.UUID,
    ) -> tuple[EmailSync, IngestionJob | None]:
        """Fetch permanent per-connection sync state and derive latest job status."""
        connection = await self.integration_service.get_connection(user, connection_id)
        sync_state = await self.sync_repo.get_by_connection_id(connection.id)
        if sync_state is None:
            raise NotFoundError("No sync state recorded for this connection yet.")
        latest_job = await self.job_repo.get_latest_for_connection(connection.id)
        return sync_state, latest_job

    async def list_jobs(
        self,
        user: User,
        *,
        connection_id: uuid.UUID | None = None,
        status: IngestionJobStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[IngestionJob], int]:
        """List ingestion jobs belonging to ``user``."""
        return await self.job_repo.list_by_user(
            user.id,
            connection_id=connection_id,
            status=status,
            limit=limit,
            offset=offset,
        )

    async def get_job(self, user: User, job_id: uuid.UUID) -> IngestionJob:
        """Fetch a single ingestion job owned by ``user``."""
        job = await self.job_repo.get_by_id_for_user(job_id, user.id)
        if job is None:
            raise NotFoundError("Ingestion job not found.")
        return job

    async def list_records(
        self,
        user: User,
        *,
        connection_id: uuid.UUID | None = None,
        ingestion_job_id: uuid.UUID | None = None,
        classification: EmailClassification | None = None,
        processing_status: RecordProcessingStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[RawFinancialRecord], int]:
        """List persisted raw financial records belonging to ``user``."""
        return await self.record_repo.list_by_user(
            user.id,
            connection_id=connection_id,
            ingestion_job_id=ingestion_job_id,
            classification=classification,
            processing_status=processing_status,
            limit=limit,
            offset=offset,
        )

    async def get_record(self, user: User, record_id: uuid.UUID) -> RawFinancialRecord:
        """Fetch a single raw financial record belonging to ``user``."""
        record = await self.record_repo.get_by_id_for_user(record_id, user.id)
        if record is None:
            raise NotFoundError("Raw financial record not found.")
        return record

    async def ignore_record(self, user: User, record_id: uuid.UUID) -> RawFinancialRecord:
        """Mark a raw financial email as ignored so it leaves the actionable review queue."""
        record = await self.get_record(user, record_id)
        record.classification = EmailClassification.IGNORED
        record.classification_reason = "user_marked_ignored"
        record.processing_status = RecordProcessingStatus.IGNORED
        await self.session.commit()
        return await self.get_record(user, record_id)

    async def ignore_records_batch(
        self,
        user: User,
        record_ids: Sequence[uuid.UUID],
    ) -> int:
        """Mark multiple user-owned raw financial emails as ignored."""
        ignored = 0
        for rec_id in record_ids:
            record = await self.record_repo.get_by_id_for_user(
                rec_id,
                user.id,
                include_attachments=False,
            )
            if record is not None:
                record.classification = EmailClassification.IGNORED
                record.classification_reason = "user_marked_ignored"
                record.processing_status = RecordProcessingStatus.IGNORED
                ignored += 1
        if ignored:
            await self.session.commit()
        return ignored

    async def smart_process_records(
        self,
        user: User,
        *,
        connection_id: uuid.UUID | None = None,
        limit: int = 100,
        use_llm_fallback: bool = True,
    ) -> tuple[int, int, int, int, list[RawFinancialRecord]]:
        """Run deterministic classification plus AI/rule extraction across pending records."""
        classified = await self.classifier.classify_pending_records(
            user.id,
            connection_id=connection_id,
            limit=limit,
        )
        extracted = await self.extractor.extract_pending_records(
            user.id,
            connection_id=connection_id,
            limit=limit,
            use_llm_fallback=use_llm_fallback,
        )
        extracted_count = sum(
            1 for r in extracted if r.processing_status == RecordProcessingStatus.EXTRACTED
        )
        ignored_count = sum(
            1 for r in classified if r.processing_status == RecordProcessingStatus.IGNORED
        ) + sum(1 for r in extracted if r.processing_status == RecordProcessingStatus.IGNORED)
        failed_count = sum(
            1 for r in extracted if r.processing_status == RecordProcessingStatus.FAILED
        )
        items = [r for r in extracted if r.processing_status == RecordProcessingStatus.EXTRACTED]
        return len(classified), extracted_count, ignored_count, failed_count, items

    async def inspect_record_attachment(
        self,
        user: User,
        *,
        record_id: uuid.UUID,
        attachment_id: str,
    ) -> AttachmentInspectionResult:
        """Download a Gmail attachment in memory, verify readability, and update metadata."""
        record = await self.get_record(user, record_id)
        if record.connection_id is None or record.gmail_message_id is None:
            raise BadRequestError("Attachment inspection requires a Gmail-backed record.")

        attachment_row = next(
            (
                att
                for att in (record.attachments or [])
                if att.gmail_attachment_id == attachment_id or str(att.id) == attachment_id
            ),
            None,
        )
        if attachment_row is None or not attachment_row.gmail_attachment_id:
            raise NotFoundError("Attachment not found on this raw financial record.")

        connection = await self.integration_service.get_connection(user, record.connection_id)
        access_token, _ = await self.integration_service.get_valid_access_token(connection)
        try:
            raw_bytes = await self.gmail_client.get_attachment(
                access_token,
                record.gmail_message_id,
                attachment_row.gmail_attachment_id,
            )
        except UnauthorizedError:
            access_token, _ = await self.integration_service.get_valid_access_token(
                connection,
                force_refresh=True,
            )
            raw_bytes = await self.gmail_client.get_attachment(
                access_token,
                record.gmail_message_id,
                attachment_row.gmail_attachment_id,
            )

        result = inspect_attachment_bytes(
            filename=attachment_row.filename,
            mime_type=attachment_row.mime_type,
            declared_size=attachment_row.file_size,
            data=raw_bytes,
            email_body_text=record.raw_content or record.snippet or "",
        )

        attachment_row.content_hash = result.content_hash
        attachment_row.is_password_protected = result.is_password_protected
        if result.password_hint:
            attachment_row.password_hint = result.password_hint
        attachment_row.processing_status = (
            AttachmentProcessingStatus.AWAITING_PASSWORD
            if result.is_password_protected
            else AttachmentProcessingStatus.PENDING
        )
        await self.session.commit()
        return result


def latest_history_from_strings(*values: str | None) -> str | None:
    """Return the numerically largest Gmail historyId string among non-empty values."""
    best_int = -1
    best_str: str | None = None
    for val in values:
        if not val:
            continue
        try:
            parsed = int(val)
        except ValueError:
            if best_str is None:
                best_str = val
            continue
        if parsed > best_int:
            best_int = parsed
            best_str = val
    return best_str
