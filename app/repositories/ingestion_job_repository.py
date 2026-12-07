"""Repository for IngestionJob lifecycle and retry persistence."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from app.models.ingestion_job import IngestionJob, IngestionJobStatus, IngestionJobType
from app.repositories.base import BaseRepository


class IngestionJobRepository(BaseRepository[IngestionJob]):
    """Data-access methods for ``ingestion_jobs``."""

    model = IngestionJob

    async def get_by_id_for_user(
        self,
        job_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> IngestionJob | None:
        """Fetch an ingestion job belonging to ``user_id``."""
        stmt = select(IngestionJob).where(
            IngestionJob.id == job_id,
            IngestionJob.user_id == user_id,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        connection_id: uuid.UUID | None = None,
        status: IngestionJobStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[IngestionJob], int]:
        """List ingestion jobs for a user, newest first."""
        filters = [IngestionJob.user_id == user_id]
        if connection_id is not None:
            filters.append(IngestionJob.connection_id == connection_id)
        if status is not None:
            filters.append(IngestionJob.status == status)

        count_stmt = select(func.count(IngestionJob.id)).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar_one()

        stmt = (
            select(IngestionJob)
            .where(*filters)
            .order_by(IngestionJob.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list((await self.session.execute(stmt)).scalars().all())
        return items, total

    async def get_latest_for_connection(
        self,
        connection_id: uuid.UUID,
    ) -> IngestionJob | None:
        """Return the most recent ingestion job for a connection."""
        stmt = (
            select(IngestionJob)
            .where(IngestionJob.connection_id == connection_id)
            .order_by(IngestionJob.created_at.desc())
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_latest_resumable_job(
        self,
        connection_id: uuid.UUID,
    ) -> IngestionJob | None:
        """Return the latest failed/partial job carrying an unfinished page checkpoint."""
        stmt = (
            select(IngestionJob)
            .where(
                IngestionJob.connection_id == connection_id,
                IngestionJob.status.in_(
                    [IngestionJobStatus.FAILED, IngestionJobStatus.PARTIAL_SUCCESS]
                ),
                IngestionJob.page_token_checkpoint.is_not(None),
                IngestionJob.retry_count < IngestionJob.max_retries,
            )
            .order_by(IngestionJob.created_at.desc())
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def create_job(
        self,
        *,
        user_id: uuid.UUID,
        connection_id: uuid.UUID | None,
        email_sync_id: uuid.UUID | None,
        job_type: IngestionJobType,
        search_query: str | None = None,
        cursor_before: str | None = None,
        page_token_checkpoint: str | None = None,
    ) -> IngestionJob:
        """Create a new IngestionJob in ``pending`` status."""
        job = IngestionJob(
            user_id=user_id,
            connection_id=connection_id,
            email_sync_id=email_sync_id,
            job_type=job_type,
            status=IngestionJobStatus.PENDING,
            search_query=search_query,
            cursor_before=cursor_before,
            page_token_checkpoint=page_token_checkpoint,
        )
        return await self.add(job)

    async def mark_running(self, job: IngestionJob) -> IngestionJob:
        """Transition a job to ``running``."""
        job.status = IngestionJobStatus.RUNNING
        if job.started_at is None:
            job.started_at = datetime.now(UTC)
        job.error_code = None
        job.error_message = None
        job.error_details = None
        await self.flush()
        return job

    async def update_progress(
        self,
        job: IngestionJob,
        *,
        discovered_delta: int = 0,
        processed_delta: int = 0,
        skipped_delta: int = 0,
        failed_delta: int = 0,
        page_token_checkpoint: str | None = None,
        cursor_after: str | None = None,
    ) -> IngestionJob:
        """Update job counters and page checkpoint mid-run."""
        job.messages_discovered += discovered_delta
        job.messages_processed += processed_delta
        job.messages_skipped += skipped_delta
        job.messages_failed += failed_delta
        job.page_token_checkpoint = page_token_checkpoint
        if cursor_after is not None:
            job.cursor_after = cursor_after
        await self.flush()
        return job

    async def mark_completed(
        self,
        job: IngestionJob,
        *,
        cursor_after: str | None = None,
        partial: bool = False,
    ) -> IngestionJob:
        """Finalize a job as ``completed`` or ``partial_success``."""
        job.status = (
            IngestionJobStatus.PARTIAL_SUCCESS if partial else IngestionJobStatus.COMPLETED
        )
        job.page_token_checkpoint = None
        if cursor_after is not None:
            job.cursor_after = cursor_after
        job.completed_at = datetime.now(UTC)
        job.next_retry_at = None
        await self.flush()
        return job

    async def mark_failed(
        self,
        job: IngestionJob,
        *,
        error_code: str,
        error_message: str,
        error_details: dict[str, Any] | None = None,
    ) -> IngestionJob:
        """Transition a job to ``failed`` and schedule exponential backoff retry if eligible."""
        job.status = IngestionJobStatus.FAILED
        job.error_code = error_code
        job.error_message = error_message
        job.error_details = error_details
        job.completed_at = datetime.now(UTC)
        if job.retry_count < job.max_retries:
            delay_seconds = 60 * (2**job.retry_count)
            job.next_retry_at = datetime.now(UTC) + timedelta(seconds=delay_seconds)
        else:
            job.next_retry_at = None
        await self.flush()
        return job
