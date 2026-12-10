"""API tests for Phase 2 Gmail sync jobs, checkpoints, retries, raw records, and attachments."""

import base64
import io
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pypdf import PdfWriter

from app.api.dependencies import get_current_user
from app.api.v1.endpoints.ingestion import (
    get_email_classification_service,
    get_email_sync_service,
    get_transaction_extraction_service,
)
from app.core.security import encrypt_secret
from app.infra.gmail import GmailClient, GoogleOAuthClient
from app.main import app
from app.models.email_attachment import AttachmentProcessingStatus
from app.models.email_sync import EmailSync
from app.models.financial_connection import (
    ConnectionProvider,
    ConnectionStatus,
    FinancialConnection,
)
from app.models.ingestion_job import IngestionJob, IngestionJobStatus, IngestionJobType
from app.models.oauth_credential import OAuthCredential
from app.models.raw_financial_record import (
    EmailClassification,
    RawFinancialRecord,
    RawSourceType,
    RecordProcessingStatus,
)
from app.models.user import User
from app.services.ingestion import (
    EmailClassificationService,
    EmailSyncService,
    TransactionExtractionService,
)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).rstrip(b"=").decode("ascii")


class _FakeSession:
    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def flush(self) -> None:
        return None


class _FakeConnRepo:
    def __init__(self, conn: FinancialConnection) -> None:
        self.conn = conn

    async def get_by_id_for_user(
        self,
        connection_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_credential: bool = False,
    ) -> FinancialConnection | None:
        _ = include_credential
        if self.conn.id == connection_id and self.conn.user_id == user_id:
            return self.conn
        return None

    async def update_status(
        self,
        connection: FinancialConnection,
        *,
        status: ConnectionStatus,
        last_error: str | None = None,
        last_synced_at: datetime | None = None,
        sync_cursor: str | None = None,
    ) -> FinancialConnection:
        connection.status = status
        connection.last_error = last_error
        if last_synced_at is not None:
            connection.last_synced_at = last_synced_at
        if sync_cursor is not None:
            connection.sync_cursor = sync_cursor
        return connection


class _FakeSyncRepo:
    def __init__(self) -> None:
        self.by_conn: dict[uuid.UUID, EmailSync] = {}

    async def get_by_connection_id(self, connection_id: uuid.UUID) -> EmailSync | None:
        return self.by_conn.get(connection_id)

    async def get_or_create_for_connection(
        self,
        *,
        user_id: uuid.UUID,
        connection_id: uuid.UUID,
        initial_sync_lookback_days: int = 365,
        initial_history_id: str | None = None,
    ) -> EmailSync:
        existing = self.by_conn.get(connection_id)
        if existing is not None:
            return existing
        now = datetime.now(UTC)
        state = EmailSync(
            id=uuid.uuid4(),
            user_id=user_id,
            connection_id=connection_id,
            initial_sync_lookback_days=initial_sync_lookback_days,
            last_history_id=initial_history_id,
            created_at=now,
            updated_at=now,
        )
        self.by_conn[connection_id] = state
        return state

    async def mark_completed(
        self,
        sync_state: EmailSync,
        *,
        synced_at: datetime,
        last_history_id: str | None = None,
        sync_query: str | None = None,
        mark_initial_completed: bool = False,
    ) -> EmailSync:
        sync_state.last_synced_at = synced_at
        if last_history_id is not None:
            sync_state.last_history_id = last_history_id
        if sync_query is not None:
            sync_state.sync_query = sync_query
        if mark_initial_completed and sync_state.initial_sync_completed_at is None:
            sync_state.initial_sync_completed_at = synced_at
        return sync_state


class _FakeJobRepo:
    def __init__(self) -> None:
        self.jobs: dict[uuid.UUID, IngestionJob] = {}

    async def get_by_id_for_user(
        self,
        job_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> IngestionJob | None:
        job = self.jobs.get(job_id)
        return job if job is not None and job.user_id == user_id else None

    async def get_latest_for_connection(
        self,
        connection_id: uuid.UUID,
    ) -> IngestionJob | None:
        matching = [j for j in self.jobs.values() if j.connection_id == connection_id]
        if not matching:
            return None
        matching.sort(key=lambda j: j.created_at, reverse=True)
        return matching[0]

    async def get_latest_resumable_job(
        self,
        connection_id: uuid.UUID,
    ) -> IngestionJob | None:
        matching = [
            j
            for j in self.jobs.values()
            if j.connection_id == connection_id
            and j.status in {IngestionJobStatus.FAILED, IngestionJobStatus.PARTIAL_SUCCESS}
            and j.page_token_checkpoint is not None
            and j.retry_count < j.max_retries
        ]
        if not matching:
            return None
        matching.sort(key=lambda j: j.created_at, reverse=True)
        return matching[0]

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        connection_id: uuid.UUID | None = None,
        status: IngestionJobStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[IngestionJob], int]:
        items = [
            j
            for j in self.jobs.values()
            if j.user_id == user_id
            and (connection_id is None or j.connection_id == connection_id)
            and (status is None or j.status == status)
        ]
        items.sort(key=lambda j: j.created_at, reverse=True)
        return items[offset : offset + limit], len(items)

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
        now = datetime.now(UTC)
        job = IngestionJob(
            id=uuid.uuid4(),
            user_id=user_id,
            connection_id=connection_id,
            email_sync_id=email_sync_id,
            job_type=job_type,
            status=IngestionJobStatus.PENDING,
            search_query=search_query,
            cursor_before=cursor_before,
            page_token_checkpoint=page_token_checkpoint,
            messages_discovered=0,
            messages_processed=0,
            messages_skipped=0,
            messages_failed=0,
            retry_count=0,
            max_retries=3,
            created_at=now,
            updated_at=now,
        )
        self.jobs[job.id] = job
        return job

    async def mark_running(self, job: IngestionJob) -> IngestionJob:
        job.status = IngestionJobStatus.RUNNING
        if job.started_at is None:
            job.started_at = datetime.now(UTC)
        job.error_code = None
        job.error_message = None
        job.error_details = None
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
        job.messages_discovered += discovered_delta
        job.messages_processed += processed_delta
        job.messages_skipped += skipped_delta
        job.messages_failed += failed_delta
        job.page_token_checkpoint = page_token_checkpoint
        if cursor_after is not None:
            job.cursor_after = cursor_after
        return job

    async def mark_completed(
        self,
        job: IngestionJob,
        *,
        cursor_after: str | None = None,
        partial: bool = False,
    ) -> IngestionJob:
        job.status = (
            IngestionJobStatus.PARTIAL_SUCCESS if partial else IngestionJobStatus.COMPLETED
        )
        job.page_token_checkpoint = None
        if cursor_after is not None:
            job.cursor_after = cursor_after
        job.completed_at = datetime.now(UTC)
        job.next_retry_at = None
        return job

    async def mark_failed(
        self,
        job: IngestionJob,
        *,
        error_code: str,
        error_message: str,
        error_details: dict[str, Any] | None = None,
    ) -> IngestionJob:
        job.status = IngestionJobStatus.FAILED
        job.error_code = error_code
        job.error_message = error_message
        job.error_details = error_details
        job.completed_at = datetime.now(UTC)
        job.next_retry_at = datetime.now(UTC) + timedelta(minutes=1)
        return job


class _FakeRecordRepo:
    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, RawFinancialRecord] = {}
        self.refreshed: list[RawFinancialRecord] = []

    async def add(self, instance: RawFinancialRecord) -> RawFinancialRecord:
        now = datetime.now(UTC)
        if getattr(instance, "id", None) is None:
            instance.id = uuid.uuid4()
        if getattr(instance, "created_at", None) is None:
            instance.created_at = now
        if getattr(instance, "updated_at", None) is None:
            instance.updated_at = now
        for att in instance.attachments or []:
            if getattr(att, "id", None) is None:
                att.id = uuid.uuid4()
            att.raw_financial_record_id = instance.id
            if getattr(att, "created_at", None) is None:
                att.created_at = now
            if getattr(att, "updated_at", None) is None:
                att.updated_at = now
        self.rows[instance.id] = instance
        return instance

    async def refresh(
        self,
        instance: RawFinancialRecord,
        *,
        attribute_names: Sequence[str] | None = None,
    ) -> RawFinancialRecord:
        _ = attribute_names
        self.refreshed.append(instance)
        return instance

    async def get_by_id_for_user(
        self,
        record_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_attachments: bool = True,
    ) -> RawFinancialRecord | None:
        _ = include_attachments
        row = self.rows.get(record_id)
        return row if row is not None and row.user_id == user_id else None

    async def get_existing_source_ids(
        self,
        connection_id: uuid.UUID,
        *,
        source_type: RawSourceType,
        source_record_ids: Sequence[str],
    ) -> set[str]:
        wanted = set(source_record_ids)
        return {
            row.source_record_id
            for row in self.rows.values()
            if row.connection_id == connection_id
            and row.source_type == source_type
            and row.source_record_id in wanted
        }

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        connection_id: uuid.UUID | None = None,
        ingestion_job_id: uuid.UUID | None = None,
        classification: EmailClassification | None = None,
        processing_status: RecordProcessingStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[RawFinancialRecord], int]:
        filtered = [
            row
            for row in self.rows.values()
            if row.user_id == user_id
            and (connection_id is None or row.connection_id == connection_id)
            and (ingestion_job_id is None or row.ingestion_job_id == ingestion_job_id)
            and (classification is None or row.classification == classification)
            and (processing_status is None or row.processing_status == processing_status)
        ]
        filtered.sort(key=lambda r: r.received_at, reverse=True)
        return filtered[offset : offset + limit], len(filtered)

    async def list_pending_for_stage(
        self,
        user_id: uuid.UUID,
        *,
        processing_status: RecordProcessingStatus,
        connection_id: uuid.UUID | None = None,
        limit: int = 100,
    ) -> list[RawFinancialRecord]:
        matched = [
            row
            for row in self.rows.values()
            if row.user_id == user_id
            and row.processing_status == processing_status
            and (connection_id is None or row.connection_id == connection_id)
        ]
        return matched[:limit]

    async def list_failed_for_retry(
        self,
        user_id: uuid.UUID,
        *,
        connection_id: uuid.UUID | None = None,
        max_retries: int = 3,
        limit: int = 100,
    ) -> list[RawFinancialRecord]:
        matched = [
            row
            for row in self.rows.values()
            if row.user_id == user_id
            and row.processing_status == RecordProcessingStatus.FAILED
            and row.retry_count < max_retries
            and (connection_id is None or row.connection_id == connection_id)
        ]
        return matched[:limit]


@pytest.mark.api
async def test_phase2_sync_job_checkpoint_retry_and_attachment_persistence() -> None:
    """Verify job lifecycle, page checkpoint recovery, redaction, and attachment metadata."""
    now = datetime.now(UTC)
    user = User(
        id=uuid.uuid4(),
        email="ingestion-test@example.com",
        full_name="Ingestion Test User",
        default_currency="INR",
        timezone="Asia/Kolkata",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    conn = FinancialConnection(
        id=uuid.uuid4(),
        user_id=user.id,
        provider=ConnectionProvider.GMAIL,
        account_email="user@gmail.com",
        display_name="user@gmail.com",
        status=ConnectionStatus.ACTIVE,
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
        sync_cursor=None,
        created_at=now,
        updated_at=now,
    )
    conn.oauth_credential = OAuthCredential(
        id=uuid.uuid4(),
        connection_id=conn.id,
        encrypted_access_token=encrypt_secret("ya29.valid"),
        encrypted_refresh_token=encrypt_secret("1//refresh"),
        token_type="Bearer",
        expires_at=now + timedelta(hours=1),
        created_at=now,
        updated_at=now,
    )

    pdf_writer = PdfWriter()
    pdf_writer.add_blank_page(width=200, height=200)
    pdf_writer.encrypt("ABCD0101")
    pdf_buf = io.BytesIO()
    pdf_writer.write(pdf_buf)
    encrypted_pdf_bytes = pdf_buf.getvalue()
    csv_bytes = b"Date,Merchant,Amount\n2026-12-07,Fries,500.00\n"

    messages_db = {
        "m-card": {
            "id": "m-card",
            "threadId": "t-1",
            "historyId": "250",
            "snippet": "INR 500 spent on Credit Card 4111 2222 3333 4321 at FRIES SHOP",
            "labelIds": ["INBOX"],
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "HDFC Bank <alerts@hdfcbank.net>"},
                    {"name": "Subject", "value": "Credit Card Alert"},
                    {"name": "Date", "value": "Mon, 07 Dec 2026 14:00:00 +0530"},
                    {"name": "DKIM-Signature", "value": "should-be-stripped"},
                ],
                "body": {
                    "data": _b64(
                        "INR 500.00 spent on Credit Card 4111 2222 3333 4321 "
                        "at FRIES SHOP. UPI Ref 11223344."
                    )
                },
            },
        },
        "m-otp": {
            "id": "m-otp",
            "threadId": "t-2",
            "historyId": "260",
            "snippet": "Your OTP is 123456",
            "labelIds": ["INBOX"],
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "HDFC Bank <alerts@hdfcbank.net>"},
                    {"name": "Subject", "value": "One Time Password (OTP)"},
                    {"name": "Date", "value": "Mon, 07 Dec 2026 14:05:00 +0530"},
                ],
                "body": {"data": _b64("Your OTP is 123456 for netbanking login.")},
            },
        },
        "m-upi": {
            "id": "m-upi",
            "threadId": "t-3",
            "historyId": "310",
            "snippet": "Rs 350 debited via UPI",
            "labelIds": ["INBOX"],
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [
                    {"name": "From", "value": "ICICI Bank <alerts@icicibank.com>"},
                    {"name": "Subject", "value": "UPI Debit Alert & Statement"},
                    {"name": "Date", "value": "Mon, 07 Dec 2026 15:00:00 +0530"},
                ],
                "parts": [
                    {
                        "mimeType": "text/plain",
                        "body": {
                            "data": _b64(
                                "Rs. 350.00 debited from A/c XX9988 via UPI to ZOMATO. "
                                "Password to open statement is first 4 letters of name + DDMM."
                            )
                        },
                    },
                    {
                        "mimeType": "application/pdf",
                        "filename": "statement.pdf",
                        "body": {
                            "attachmentId": "att-pdf-1",
                            "size": len(encrypted_pdf_bytes),
                        },
                    },
                    {
                        "mimeType": "text/csv",
                        "filename": "statement.csv",
                        "body": {
                            "attachmentId": "att-csv-1",
                            "size": len(csv_bytes),
                        },
                    },
                ],
            },
        },
    }

    attachments_db = {
        "att-pdf-1": base64.urlsafe_b64encode(encrypted_pdf_bytes).rstrip(b"=").decode("ascii"),
        "att-csv-1": base64.urlsafe_b64encode(csv_bytes).rstrip(b"=").decode("ascii"),
    }

    state_ctrl: dict[str, Any] = {
        "fail_page_2_once": True,
        "last_q": None,
    }

    def gmail_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/users/me/history"):
            return httpx.Response(
                200,
                json={
                    "historyId": "310",
                    "history": [{"messagesAdded": [{"message": {"id": "m-upi"}}]}],
                },
            )
        if path.endswith("/users/me/messages"):
            state_ctrl["last_q"] = request.url.params.get("q")
            page = request.url.params.get("pageToken")
            if page == "p2":
                if state_ctrl["fail_page_2_once"]:
                    state_ctrl["fail_page_2_once"] = False
                    return httpx.Response(503, json={"error": {"message": "Temporary outage"}})
                return httpx.Response(200, json={"messages": [{"id": "m-otp"}]})
            return httpx.Response(
                200,
                json={"messages": [{"id": "m-card"}], "nextPageToken": "p2"},
            )
        for att_id, att_data in attachments_db.items():
            if path.endswith(f"/attachments/{att_id}"):
                return httpx.Response(200, json={"size": 100, "data": att_data})
        for msg_id, payload in messages_db.items():
            if path.endswith(f"/users/me/messages/{msg_id}"):
                return httpx.Response(200, json=payload)
        return httpx.Response(404)

    fake_session = _FakeSession()
    fake_sync_repo = _FakeSyncRepo()
    fake_job_repo = _FakeJobRepo()
    fake_record_repo = _FakeRecordRepo()
    fake_conn_repo = _FakeConnRepo(conn)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gmail_handler)) as mock_http:
        gmail_client = GmailClient(http_client=mock_http)
        oauth_client = GoogleOAuthClient(
            client_id="cid",
            client_secret="csec",
            http_client=mock_http,
        )

        sync_service = EmailSyncService(
            fake_session,  # type: ignore[arg-type]
            oauth_client=oauth_client,
            gmail_client=gmail_client,
        )
        sync_service.sync_repo = fake_sync_repo  # type: ignore[assignment]
        sync_service.job_repo = fake_job_repo  # type: ignore[assignment]
        sync_service.record_repo = fake_record_repo  # type: ignore[assignment]
        sync_service.integration_service.connection_repo = fake_conn_repo  # type: ignore[assignment]
        sync_service.classifier.record_repo = fake_record_repo  # type: ignore[assignment]
        sync_service.extractor.record_repo = fake_record_repo  # type: ignore[assignment]

        classifier_service = EmailClassificationService(fake_session)  # type: ignore[arg-type]
        classifier_service.record_repo = fake_record_repo  # type: ignore[assignment]

        extraction_service = TransactionExtractionService(fake_session)  # type: ignore[arg-type]
        extraction_service.record_repo = fake_record_repo  # type: ignore[assignment]

        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_email_sync_service] = lambda: sync_service
        app.dependency_overrides[get_email_classification_service] = lambda: classifier_service
        app.dependency_overrides[get_transaction_extraction_service] = lambda: extraction_service

        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                # 1. Initial sync persists page 1 (m-card, redacted), fails on page 2 -> checkpoint
                failed_sync = await client.post(
                    "/api/v1/ingestion/gmail/sync",
                    json={"connection_id": str(conn.id), "auto_process": True},
                )
                assert failed_sync.status_code == 502

                card_rec = next(iter(fake_record_repo.rows.values()))
                assert card_rec.is_redacted is True
                assert card_rec.retained_until is not None
                assert card_rec.source_record_id == "m-card"
                assert "4111 2222 3333" not in (card_rec.raw_content or "")
                assert "XXXX4321" in (card_rec.raw_content or "")
                assert "dkim-signature" not in card_rec.raw_headers

                sync_state_res = await client.get(f"/api/v1/ingestion/sync-state/{conn.id}")
                assert sync_state_res.status_code == 200
                sync_state = sync_state_res.json()
                assert sync_state["initial_sync_lookback_days"] == 365
                assert sync_state["latest_job_status"] == "failed"
                assert sync_state["latest_checkpoint_page_token"] == "p2"
                assert sync_state["initial_sync_completed_at"] is None
                failed_job_id = sync_state["latest_job_id"]

                # 2. Retry failed job -> resumes from checkpoint 'p2', finishes initial sync
                retry_res = await client.post(f"/api/v1/ingestion/jobs/{failed_job_id}/retry")
                assert retry_res.status_code == 200
                r_data = retry_res.json()
                assert r_data["job_id"] == failed_job_id
                assert r_data["job_status"] == "completed"
                assert r_data["fetched_count"] == 1
                assert r_data["ignored_count"] == 1
                assert r_data["sync_cursor"] == "260"

                job_detail = await client.get(f"/api/v1/ingestion/jobs/{failed_job_id}")
                assert job_detail.status_code == 200
                assert job_detail.json()["retry_count"] == 1
                assert job_detail.json()["messages_processed"] == 2
                assert job_detail.json()["page_token_checkpoint"] is None

                # 3. Incremental history sync picks up m-upi with 2 EmailAttachments
                inc_res = await client.post(
                    "/api/v1/ingestion/gmail/sync",
                    json={"connection_id": str(conn.id), "auto_process": False},
                )
                assert inc_res.status_code == 200
                inc = inc_res.json()
                assert inc["job_type"] == "incremental_sync"
                assert inc["sync_mode"] == "incremental_history"
                assert inc["fetched_count"] == 1
                upi_record = inc["records"][0]
                assert upi_record["source_record_id"] == "m-upi"
                assert len(upi_record["attachments"]) == 2
                assert upi_record["attachments"][0]["storage_location"] is None
                assert upi_record["attachments"][0]["processing_status"] == (
                    AttachmentProcessingStatus.PENDING.value
                )
                assert "DDMM" in (upi_record["attachments"][0]["password_hint"] or "")

                # 4. Classify + Extract via standalone endpoints
                cls_res = await client.post(
                    "/api/v1/ingestion/records/classify",
                    json={"connection_id": str(conn.id)},
                )
                assert cls_res.status_code == 200
                assert cls_res.json()["processed_count"] == 1

                ext_res = await client.post(
                    "/api/v1/ingestion/records/extract",
                    json={"connection_id": str(conn.id)},
                )
                assert ext_res.status_code == 200
                extracted_rec = ext_res.json()["items"][0]
                assert extracted_rec["extracted_payload"]["amount"] == "350.00"

                # 5. Inspect attachment updates EmailAttachment hash + awaiting_password status
                rec_id = extracted_rec["id"]
                inspect_res = await client.post(
                    f"/api/v1/ingestion/records/{rec_id}/attachments/att-pdf-1/inspect"
                )
                assert inspect_res.status_code == 200
                assert inspect_res.json()["is_password_protected"] is True

                rec_detail = await client.get(f"/api/v1/ingestion/records/{rec_id}")
                assert rec_detail.status_code == 200
                pdf_att = rec_detail.json()["attachments"][0]
                assert pdf_att["storage_location"] is None
                assert pdf_att["content_hash"] == inspect_res.json()["content_hash"]
                assert pdf_att["is_password_protected"] is True
                assert pdf_att["processing_status"] == "awaiting_password"

                # 6. List jobs and raw records
                jobs_res = await client.get("/api/v1/ingestion/jobs")
                assert jobs_res.status_code == 200
                assert jobs_res.json()["total"] == 2

                recs_res = await client.get(
                    "/api/v1/ingestion/records",
                    params={"processing_status": "extracted"},
                )
                assert recs_res.status_code == 200
                assert recs_res.json()["total"] == 2
        finally:
            app.dependency_overrides.clear()



@pytest.mark.api
async def test_initial_sync_runs_full_list_even_when_oauth_prepopulates_sync_cursor() -> None:
    """First sync must scan historical messages even when OAuth pre-populates sync_cursor."""
    now = datetime.now(UTC)
    user = User(
        id=uuid.uuid4(),
        email="oauth-cursor@example.com",
        full_name="OAuth Cursor",
        default_currency="INR",
        timezone="Asia/Kolkata",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    conn = FinancialConnection(
        id=uuid.uuid4(),
        user_id=user.id,
        provider=ConnectionProvider.GMAIL,
        account_email="oauth-cursor@gmail.com",
        status=ConnectionStatus.ACTIVE,
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
        sync_cursor="3949941",
        created_at=now,
        updated_at=now,
    )
    conn.oauth_credential = OAuthCredential(
        id=uuid.uuid4(),
        connection_id=conn.id,
        encrypted_access_token=encrypt_secret("ya29-valid"),
        encrypted_refresh_token=encrypt_secret("1//refresh"),
        token_type="Bearer",
        scope="https://www.googleapis.com/auth/gmail.readonly",
        expires_at=now + timedelta(hours=1),
        created_at=now,
        updated_at=now,
    )

    fake_session = _FakeSession()
    fake_conn_repo = _FakeConnRepo(conn)
    fake_sync_repo = _FakeSyncRepo()
    fake_job_repo = _FakeJobRepo()
    fake_record_repo = _FakeRecordRepo()

    list_calls = 0
    history_calls = 0

    def gmail_handler(request: httpx.Request) -> httpx.Response:
        nonlocal list_calls, history_calls
        path = request.url.path
        if path == "/gmail/v1/users/me/messages":
            list_calls += 1
            return httpx.Response(200, json={"messages": [{"id": "msg-hist-1"}]})
        if path == "/gmail/v1/users/me/messages/msg-hist-1":
            return httpx.Response(
                200,
                json={
                    "id": "msg-hist-1",
                    "threadId": "thr-1",
                    "historyId": "3949950",
                    "snippet": "Rs. 450.00 debited",
                    "internalDate": str(int(now.timestamp() * 1000)),
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": "alerts@hdfcbank.net"},
                            {"name": "Subject", "value": "Debit alert: INR 450.00 spent via UPI"},
                            {"name": "Date", "value": "Tue, 08 Dec 2026 10:00:00 +0000"},
                        ],
                        "body": {
                            "data": _b64(
                                "Dear Customer, Rs. 450.00 debited from A/c XX1234 "
                                "to Swiggy via UPI."
                            )
                        },
                        "parts": [],
                    },
                },
            )
        if path == "/gmail/v1/users/me/history":
            history_calls += 1
            return httpx.Response(200, json={"history": [], "historyId": "3949955"})
        return httpx.Response(404, json={"error": "not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(gmail_handler)) as mock_http:
        gmail_client = GmailClient(http_client=mock_http)
        sync_service = EmailSyncService(
            fake_session,  # type: ignore[arg-type]
            gmail_client=gmail_client,
            oauth_client=GoogleOAuthClient(),
        )
        sync_service.sync_repo = fake_sync_repo  # type: ignore[assignment]
        sync_service.job_repo = fake_job_repo  # type: ignore[assignment]
        sync_service.record_repo = fake_record_repo  # type: ignore[assignment]
        sync_service.integration_service.connection_repo = fake_conn_repo  # type: ignore[assignment]
        sync_service.classifier.record_repo = fake_record_repo  # type: ignore[assignment]
        sync_service.extractor.record_repo = fake_record_repo  # type: ignore[assignment]

        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_email_sync_service] = lambda: sync_service

        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                resp1 = await client.post(
                    "/api/v1/ingestion/gmail/sync",
                    json={"connection_id": str(conn.id), "full_sync": False},
                )
                assert resp1.status_code == 200
                data1 = resp1.json()
                assert data1["job_type"] == IngestionJobType.INITIAL_SYNC.value
                assert data1["sync_mode"] == "full_list"
                assert data1["search_query"] is not None
                assert data1["fetched_count"] == 1
                assert {record.id for record in fake_record_repo.refreshed} == set(
                    fake_record_repo.rows
                )
                assert list_calls == 1
                assert history_calls == 0

                sync_state = fake_sync_repo.by_conn[conn.id]
                assert sync_state.initial_sync_completed_at is not None

                resp2 = await client.post(
                    "/api/v1/ingestion/gmail/sync",
                    json={"connection_id": str(conn.id), "full_sync": False},
                )
                assert resp2.status_code == 200
                data2 = resp2.json()
                assert data2["job_type"] == IngestionJobType.INCREMENTAL_SYNC.value
                assert data2["sync_mode"] == "incremental_history"
                assert data2["sync_cursor"] == "3949955"
                assert history_calls == 1
        finally:
            app.dependency_overrides.clear()


@pytest.mark.api
async def test_queue_gmail_backfill_returns_pollable_job() -> None:
    """Queue a full backfill asynchronously and retrieve its persisted job status."""
    now = datetime.now(UTC)
    user = User(
        id=uuid.uuid4(),
        email="backfill@example.com",
        full_name="Backfill User",
        default_currency="INR",
        timezone="Asia/Kolkata",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    connection_id = uuid.uuid4()
    job = SimpleNamespace(
        id=uuid.uuid4(),
        connection_id=connection_id,
        email_sync_id=uuid.uuid4(),
        job_type=IngestionJobType.INITIAL_SYNC,
        status=IngestionJobStatus.PENDING,
        search_query="newer_than:365d ({debited credited transaction UPI})",
        cursor_before=None,
        cursor_after=None,
        page_token_checkpoint=None,
        use_default_query=True,
        auto_process=True,
        use_llm_fallback=False,
        messages_discovered=0,
        messages_processed=0,
        messages_skipped=0,
        messages_failed=0,
        retry_count=0,
        max_retries=3,
        next_retry_at=None,
        started_at=None,
        completed_at=None,
        error_code=None,
        error_message=None,
        error_details=None,
        created_at=now,
        updated_at=now,
    )

    class _QueuedService:
        received_options: dict[str, Any] | None = None

        async def enqueue_gmail_backfill(
            self,
            current_user: User,
            **options: Any,
        ) -> SimpleNamespace:
            assert current_user.id == user.id
            self.received_options = options
            return job

        async def get_job(self, current_user: User, job_id: uuid.UUID) -> SimpleNamespace:
            assert current_user.id == user.id
            assert job_id == job.id
            return job

    service = _QueuedService()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_email_sync_service] = lambda: service
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            queued = await client.post(
                "/api/v1/ingestion/gmail/sync/jobs",
                json={"connection_id": str(connection_id), "lookback_days": 365},
            )
            assert queued.status_code == 202
            assert queued.json()["status"] == IngestionJobStatus.PENDING.value
            assert queued.json()["messages_processed"] == 0
            assert service.received_options is not None
            assert service.received_options["lookback_days"] == 365
            assert service.received_options["auto_process"] is True
            assert service.received_options["use_llm_fallback"] is False

            polled = await client.get(f"/api/v1/ingestion/jobs/{job.id}")
            assert polled.status_code == 200
            assert polled.json()["id"] == str(job.id)
            assert polled.json()["status"] == IngestionJobStatus.PENDING.value
    finally:
        app.dependency_overrides.clear()
