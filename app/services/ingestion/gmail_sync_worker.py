"""PostgreSQL-backed worker for durable Gmail backfill jobs."""

import asyncio
import logging
import uuid

from app.core.exceptions import AppError, NotFoundError
from app.db.session import async_session_factory, dispose_engine
from app.models.ingestion_job import IngestionJob, IngestionJobStatus, IngestionJobType
from app.models.user import User
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.services.ingestion.email_sync_service import EmailSyncService
from app.services.statement_import_service import StatementImportService

logger = logging.getLogger("app.ingestion.worker")


async def _claim_next_job() -> uuid.UUID | None:
    async with async_session_factory() as session:
        repository = IngestionJobRepository(session)
        job = await repository.claim_next_sync_job()
        job_id = job.id if job is not None else None
        await session.commit()
        return job_id


async def _mark_unexpected_failure(job_id: uuid.UUID, exc: Exception) -> None:
    async with async_session_factory() as session:
        repository = IngestionJobRepository(session)
        job = await repository.get_by_id(job_id)
        if job is None or job.status != IngestionJobStatus.RUNNING:
            return

        details = (
            exc.details
            if isinstance(exc, AppError) and isinstance(exc.details, dict)
            else None
        )
        await repository.mark_failed(
            job,
            error_code=exc.error_code if isinstance(exc, AppError) else "worker_error",
            error_message=str(exc),
            error_details=details,
        )
        await session.commit()


async def _process_job(job_id: uuid.UUID) -> None:
    async with async_session_factory() as session:
        job = await session.get(IngestionJob, job_id)
        if job is None:
            raise NotFoundError("Claimed worker job no longer exists.")

        user = await session.get(User, job.user_id)
        if user is None:
            raise NotFoundError("Worker job owner no longer exists.")

        if job.job_type == IngestionJobType.STATEMENT_UPLOAD:
            await StatementImportService(session).execute_queued_statement_job(user, job)
            logger.info("Completed background statement job %s", job_id)
            return

        if job.connection_id is None:
            raise NotFoundError("Claimed Gmail sync job has no connection.")

        result = await EmailSyncService(session).sync_gmail_messages(
            user,
            connection_id=job.connection_id,
            query=job.search_query,
            use_default_query=job.use_default_query,
            max_messages=None,
            full_sync=True,
            auto_process=job.auto_process,
            use_llm_fallback=job.use_llm_fallback,
            resume_job=job,
            collect_records=False,
        )
        logger.info(
            "Completed Gmail backfill job %s: fetched=%d skipped=%d failed=%d",
            job_id,
            result.fetched_count,
            result.skipped_existing_count,
            result.failed_count,
        )


async def run_worker(*, poll_interval: float = 2.0, once: bool = False) -> None:
    """Continuously claim and process durable sync jobs, or process one job and exit."""
    claim_failures = 0
    while True:
        try:
            job_id = await _claim_next_job()
        except Exception:
            claim_failures += 1
            delay = min(max(poll_interval, 1.0) * (2 ** min(claim_failures - 1, 5)), 30.0)
            logger.exception(
                "Worker could not reach the database to claim a job; retrying in %.1f seconds (attempt %d).",
                delay,
                claim_failures,
            )
            if once:
                raise
            await asyncio.sleep(delay)
            continue

        claim_failures = 0
        if job_id is None:
            if once:
                return
            await asyncio.sleep(poll_interval)
            continue

        try:
            await _process_job(job_id)
        except Exception as exc:
            logger.exception("Gmail sync worker failed on job %s.", job_id)
            try:
                await _mark_unexpected_failure(job_id, exc)
            except Exception:
                logger.exception(
                    "Could not save the failure for worker job %s. It will remain recoverable after the database returns.",
                    job_id,
                )

        if once:
            return


async def run_worker_with_engine_cleanup(
    *,
    poll_interval: float = 2.0,
    once: bool = False,
) -> None:
    """Run the worker and dispose of its shared async engine on shutdown."""
    try:
        await run_worker(poll_interval=poll_interval, once=once)
    finally:
        await dispose_engine()
