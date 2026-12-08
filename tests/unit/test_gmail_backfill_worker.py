"""Tests for unbounded, memory-bounded Gmail backfill page processing."""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest

from app.models.email_sync import EmailSync
from app.models.ingestion_job import IngestionJob
from app.models.raw_financial_record import RawFinancialRecord
from app.models.user import User
from app.services.ingestion.email_sync_service import EmailSyncService


class _FakeSession:
    async def commit(self) -> None:
        return None


class _PagedGmailClient:
    def __init__(self) -> None:
        self.calls: list[str | None] = []
        self.pages = {
            None: ([f"message-{index}" for index in range(100)], "page-2"),
            "page-2": ([f"message-{index}" for index in range(100, 200)], "page-3"),
            "page-3": (["message-200"], None),
        }

    async def list_message_ids(
        self,
        _access_token: str,
        *,
        query: str | None,
        max_results: int,
        page_token: str | None = None,
    ) -> tuple[list[str], str | None]:
        assert query == "newer_than:365d"
        assert max_results == 100
        self.calls.append(page_token)
        return self.pages[page_token]


class _ProgressJobRepository:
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
        job.messages_discovered += discovered_delta
        job.messages_processed += processed_delta
        job.messages_skipped += skipped_delta
        job.messages_failed += failed_delta
        job.page_token_checkpoint = page_token_checkpoint
        job.cursor_after = cursor_after
        return job


class _UnlimitedBackfillService(EmailSyncService):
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
        _ = user, connection_id, job, access_token, auto_process, use_llm_fallback
        records = cast(list[RawFinancialRecord], [object() for _ in page_ids])
        return records, 0, 0, 0, 0, 0, None


@pytest.mark.unit
async def test_backfill_walks_all_pages_without_retaining_records() -> None:
    """Process beyond 500 messages while retaining only page-sized records in memory."""
    now = datetime.now(UTC)
    user = User(
        id=uuid.uuid4(),
        email="worker@example.com",
        created_at=now,
        updated_at=now,
    )
    job = cast(
        IngestionJob,
        SimpleNamespace(
            page_token_checkpoint=None,
            messages_discovered=0,
            messages_processed=0,
            messages_skipped=0,
            messages_failed=0,
            cursor_after=None,
        ),
    )
    sync_state = cast(EmailSync, SimpleNamespace(last_history_id=None))
    gmail_client = _PagedGmailClient()
    service = _UnlimitedBackfillService(_FakeSession())  # type: ignore[arg-type]
    service.gmail_client = gmail_client  # type: ignore[assignment]
    service.job_repo = _ProgressJobRepository()  # type: ignore[assignment]

    result = await service._sync_by_list_pages(
        user=user,
        connection_id=uuid.uuid4(),
        sync_state=sync_state,
        job=job,
        access_token="test-token",
        list_query="newer_than:365d",
        max_messages=None,
        auto_process=True,
        use_llm_fallback=False,
        collect_records=False,
    )

    assert gmail_client.calls == [None, "page-2", "page-3"]
    assert result[0] == []
    assert job.messages_discovered == 201
    assert job.messages_processed == 201
