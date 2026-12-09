"""Repository for EmailAttachment metadata persistence."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.models.email_attachment import AttachmentProcessingStatus, EmailAttachment
from app.repositories.base import BaseRepository


class EmailAttachmentRepository(BaseRepository[EmailAttachment]):
    """Data-access methods for ``email_attachments``."""

    model = EmailAttachment

    async def get_by_id_for_user(
        self,
        attachment_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_record: bool = False,
    ) -> EmailAttachment | None:
        """Fetch a single attachment belonging to ``user_id``."""
        stmt = select(EmailAttachment).where(
            EmailAttachment.id == attachment_id,
            EmailAttachment.user_id == user_id,
        )
        if include_record:
            stmt = stmt.options(selectinload(EmailAttachment.raw_record))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_record_and_gmail_id(
        self,
        raw_record_id: uuid.UUID,
        gmail_attachment_id: str,
    ) -> EmailAttachment | None:
        """Fetch an attachment by parent raw record and Gmail attachment ID."""
        stmt = select(EmailAttachment).where(
            EmailAttachment.raw_financial_record_id == raw_record_id,
            EmailAttachment.gmail_attachment_id == gmail_attachment_id,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_record(self, raw_record_id: uuid.UUID) -> list[EmailAttachment]:
        """Return all attachments attached to a raw financial record."""
        stmt = (
            select(EmailAttachment)
            .where(EmailAttachment.raw_financial_record_id == raw_record_id)
            .order_by(EmailAttachment.created_at.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        processing_status: AttachmentProcessingStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[EmailAttachment]:
        """List attachments owned by ``user_id`` with optional status filtering."""
        stmt = select(EmailAttachment).where(EmailAttachment.user_id == user_id)
        if processing_status is not None:
            stmt = stmt.where(EmailAttachment.processing_status == processing_status)
        stmt = stmt.order_by(EmailAttachment.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_with_record_by_user(
        self,
        user_id: uuid.UUID,
        *,
        processing_status: AttachmentProcessingStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[EmailAttachment], int]:
        """List attachments with parent email metadata and total count."""
        filters = [EmailAttachment.user_id == user_id]
        if processing_status is not None:
            filters.append(EmailAttachment.processing_status == processing_status)
        count_stmt = select(func.count(EmailAttachment.id)).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar_one()

        stmt = (
            select(EmailAttachment)
            .where(*filters)
            .options(selectinload(EmailAttachment.raw_record))
            .order_by(EmailAttachment.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list((await self.session.execute(stmt)).scalars().all())
        return items, total
