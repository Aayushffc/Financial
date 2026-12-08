"""Repository for persistent assistant conversations and messages."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.models.conversation import AssistantConversation, AssistantMessage
from app.repositories.base import BaseRepository


class AssistantConversationRepository(BaseRepository[AssistantConversation]):
    """Data-access methods scoped strictly to ``user_id`` for assistant conversations."""

    model = AssistantConversation

    async def get_by_id_for_user(
        self,
        conversation_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        include_messages: bool = True,
    ) -> AssistantConversation | None:
        """Fetch one conversation owned by ``user_id``."""
        stmt = select(AssistantConversation).where(
            AssistantConversation.id == conversation_id,
            AssistantConversation.user_id == user_id,
        )
        if include_messages:
            stmt = stmt.options(selectinload(AssistantConversation.messages))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_user(
        self,
        user_id: uuid.UUID,
        *,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AssistantConversation], int]:
        """List user conversations ordered by most recent activity."""
        filters = [AssistantConversation.user_id == user_id]
        if not include_archived:
            filters.append(AssistantConversation.is_archived.is_(False))

        count_stmt = select(func.count(AssistantConversation.id)).where(*filters)
        total = (await self.session.execute(count_stmt)).scalar_one()

        stmt = (
            select(AssistantConversation)
            .where(*filters)
            .order_by(
                AssistantConversation.last_message_at.desc().nullslast(),
                AssistantConversation.updated_at.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self.session.execute(stmt)).scalars().all())
        return rows, total

    async def list_recent_messages(
        self,
        conversation_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        limit: int = 12,
    ) -> list[AssistantMessage]:
        """Load the most recent messages for a conversation in chronological order."""
        stmt = (
            select(AssistantMessage)
            .where(
                AssistantMessage.conversation_id == conversation_id,
                AssistantMessage.user_id == user_id,
            )
            .order_by(AssistantMessage.created_at.desc())
            .limit(limit)
        )
        desc_rows = list((await self.session.execute(stmt)).scalars().all())
        desc_rows.reverse()
        return desc_rows

    async def add_message(self, message: AssistantMessage) -> AssistantMessage:
        """Persist a new AssistantMessage row and flush for ID/timestamps."""
        self.session.add(message)
        await self.session.flush()
        return message
