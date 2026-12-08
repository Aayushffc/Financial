"""Repository for RawFinancialRecord persistence and pipeline queries."""

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.models.raw_financial_record import (
    EmailClassification,
    RawFinancialRecord,
    RawSourceType,
    RecordProcessingStatus,
)
from app.repositories.base import BaseRepository


class RawFinancialRecordRepository(BaseRepository[RawFinancialRecord]):
    """Data-access methods for ``raw_financial_records``."""

    model = RawFinancialRecord

    async def get_by_id_for_user(
        self,
        record_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_attachments: bool = True,
    ) -> RawFinancialRecord | None:
        """Fetch a single raw financial record belonging to ``user_id``."""
        stmt = select(RawFinancialRecord).where(
            RawFinancialRecord.id == record_id,
            RawFinancialRecord.user_id == user_id,
        )
        if include_attachments:
            stmt = stmt.options(selectinload(RawFinancialRecord.attachments))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_existing_source_ids(
        self,
        connection_id: uuid.UUID,
        *,
        source_type: RawSourceType,
        source_record_ids: Sequence[str],
    ) -> set[str]:
        """Return ``source_record_ids`` already persisted for ``connection_id`` and source."""
        if not source_record_ids:
            return set()
        stmt = select(RawFinancialRecord.source_record_id).where(
            RawFinancialRecord.connection_id == connection_id,
            RawFinancialRecord.source_type == source_type,
            RawFinancialRecord.source_record_id.in_(list(source_record_ids)),
        )
        result = await self.session.execute(stmt)
        return set(result.scalars().all())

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
        """List raw financial records for a user with optional filters and pagination."""
        filters = [RawFinancialRecord.user_id == user_id]
        if connection_id is not None:
            filters.append(RawFinancialRecord.connection_id == connection_id)
        if ingestion_job_id is not None:
            filters.append(RawFinancialRecord.ingestion_job_id == ingestion_job_id)
        if classification is not None:
            filters.append(RawFinancialRecord.classification == classification)
        if processing_status is not None:
            filters.append(RawFinancialRecord.processing_status == processing_status)

        count_stmt = select(func.count(RawFinancialRecord.id)).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar_one()

        stmt = (
            select(RawFinancialRecord)
            .where(*filters)
            .options(selectinload(RawFinancialRecord.attachments))
            .order_by(RawFinancialRecord.received_at.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list((await self.session.execute(stmt)).scalars().all())
        return items, total

    async def list_pending_for_stage(
        self,
        user_id: uuid.UUID,
        *,
        processing_status: RecordProcessingStatus,
        connection_id: uuid.UUID | None = None,
        limit: int = 100,
    ) -> list[RawFinancialRecord]:
        """Fetch raw records ready for classification, extraction, or retry."""
        stmt = (
            select(RawFinancialRecord)
            .where(
                RawFinancialRecord.user_id == user_id,
                RawFinancialRecord.processing_status == processing_status,
            )
            .options(selectinload(RawFinancialRecord.attachments))
            .order_by(RawFinancialRecord.received_at.asc())
            .limit(limit)
        )
        if connection_id is not None:
            stmt = stmt.where(RawFinancialRecord.connection_id == connection_id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_failed_for_retry(
        self,
        user_id: uuid.UUID,
        *,
        connection_id: uuid.UUID | None = None,
        max_retries: int = 3,
        limit: int = 100,
    ) -> list[RawFinancialRecord]:
        """Fetch failed records eligible for automated or manual retry."""
        stmt = (
            select(RawFinancialRecord)
            .where(
                RawFinancialRecord.user_id == user_id,
                RawFinancialRecord.processing_status == RecordProcessingStatus.FAILED,
                RawFinancialRecord.retry_count < max_retries,
            )
            .options(selectinload(RawFinancialRecord.attachments))
            .order_by(RawFinancialRecord.received_at.asc())
            .limit(limit)
        )
        if connection_id is not None:
            stmt = stmt.where(RawFinancialRecord.connection_id == connection_id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())


    async def list_with_extracted_payload(
        self,
        user_id: uuid.UUID,
        *,
        limit: int = 500,
    ) -> list[RawFinancialRecord]:
        """Fetch recent raw financial records carrying an extracted_payload for discovery."""
        stmt = (
            select(RawFinancialRecord)
            .where(
                RawFinancialRecord.user_id == user_id,
                RawFinancialRecord.extracted_payload.is_not(None),
            )
            .order_by(RawFinancialRecord.received_at.desc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())


    async def list_for_rag_promotion(
        self,
        user_id: uuid.UUID,
        *,
        classifications: Sequence[EmailClassification],
        limit: int = 100,
    ) -> list[RawFinancialRecord]:
        """Fetch recent high-signal raw records suitable for RAG document promotion."""
        if not classifications:
            return []
        stmt = (
            select(RawFinancialRecord)
            .where(
                RawFinancialRecord.user_id == user_id,
                RawFinancialRecord.classification.in_(list(classifications)),
            )
            .order_by(RawFinancialRecord.received_at.desc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())
