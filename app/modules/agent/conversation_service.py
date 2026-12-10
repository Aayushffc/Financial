"""Batch 6 Conversational Intelligence Service managing persistent multi-turn chats."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.models.conversation import AssistantConversation, AssistantMessage, MessageRole
from app.models.user import User
from app.modules.agent.schemas import (
    AgentQuestionRequest,
    ConversationChatRequest,
    ConversationCreateRequest,
    ConversationListResponse,
    ConversationMessageResponse,
    ConversationResponse,
    ConversationTurnResponse,
)
from app.modules.agent.service import FinancialAgentService
from app.repositories.conversation_repository import AssistantConversationRepository


def _derive_title(text: str, explicit: str | None = None) -> str:
    """Build a readable conversation title from explicit input or the opening prompt."""
    if explicit and explicit.strip():
        return explicit.strip()[:200]
    compact = " ".join(text.split())
    if not compact:
        return "Financial Assistant Chat"
    return compact if len(compact) <= 72 else f"{compact[:69].rstrip()}..."


def _serialize_message(msg: AssistantMessage) -> ConversationMessageResponse:
    """Serialize ``AssistantMessage`` cleanly without touching lazy relationships."""
    return ConversationMessageResponse(
        id=msg.id,
        conversation_id=msg.conversation_id,
        role=msg.role,
        content=msg.content,
        intent=msg.intent,
        grounded=msg.grounded is True,
        confidence=msg.confidence,
        needs_clarification=msg.needs_clarification is True,
        clarification_questions=list(msg.clarification_questions or []),
        used_tools=list(msg.used_tools or []),
        sources=list(msg.sources or []),
        citations=list(msg.citations or []),
        warnings=list(msg.warnings or []),
        trace=list(msg.trace or []),
        input_tokens=msg.input_tokens or 0,
        output_tokens=msg.output_tokens or 0,
        total_tokens=msg.total_tokens or 0,
        created_at=msg.created_at,
    )


def _serialize_conversation(
    conv: AssistantConversation,
    *,
    messages: list[AssistantMessage] | None = None,
) -> ConversationResponse:
    """Serialize ``AssistantConversation`` safely without implicit lazy loads."""
    resolved = [_serialize_message(m) for m in messages] if messages is not None else []
    return ConversationResponse(
        id=conv.id,
        title=conv.title,
        is_archived=conv.is_archived is True,
        last_message_at=conv.last_message_at,
        context_summary=dict(conv.context_summary or {}),
        created_at=conv.created_at,
        updated_at=conv.updated_at,
        messages=resolved,
    )


class ConversationService:
    """Coordinates persistent multi-turn assistant conversations, history, and context."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        agent_service: FinancialAgentService | None = None,
    ) -> None:
        """Initialize conversation service with DB repository and LangGraph agent."""
        self.session = session
        self.repo = AssistantConversationRepository(session)
        self.agent_service = agent_service or FinancialAgentService(session)

    async def create_conversation(
        self,
        user: User,
        payload: ConversationCreateRequest,
    ) -> ConversationResponse:
        """Create a new empty assistant conversation owned by ``user``."""
        conv = AssistantConversation(
            user_id=user.id,
            title=_derive_title("", payload.title),
            context_summary={},
        )
        await self.repo.add(conv)
        result = _serialize_conversation(conv, messages=[])
        await self.session.commit()
        return result

    async def list_conversations(
        self,
        user: User,
        *,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> ConversationListResponse:
        """List persistent conversations belonging to ``user``."""
        rows, total = await self.repo.list_by_user(
            user.id,
            include_archived=include_archived,
            limit=limit,
            offset=offset,
        )
        return ConversationListResponse(
            items=[_serialize_conversation(row) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def get_conversation(
        self,
        user: User,
        conversation_id: uuid.UUID,
    ) -> ConversationResponse:
        """Fetch one conversation and its ordered messages owned by ``user``."""
        conv = await self.repo.get_by_id_for_user(
            conversation_id,
            user.id,
            include_messages=True,
        )
        if conv is None:
            raise NotFoundError("Conversation not found")
        return _serialize_conversation(conv, messages=list(conv.messages))

    async def archive_conversation(
        self,
        user: User,
        conversation_id: uuid.UUID,
    ) -> ConversationResponse:
        """Archive a conversation owned by ``user``."""
        conv = await self.repo.get_by_id_for_user(
            conversation_id,
            user.id,
            include_messages=False,
        )
        if conv is None:
            raise NotFoundError("Conversation not found")
        conv.is_archived = True
        await self.repo.flush()
        await self.repo.refresh(conv, attribute_names=["updated_at"])
        result = _serialize_conversation(conv)
        await self.session.commit()
        return result

    async def chat(
        self,
        user: User,
        payload: ConversationChatRequest,
        *,
        history_limit: int = 10,
        now: datetime | None = None,
    ) -> ConversationTurnResponse:
        """Execute one grounded conversational turn, persisting history and working memory."""
        recent: list[AssistantMessage] = []
        if payload.conversation_id is not None:
            conv = await self.repo.get_by_id_for_user(
                payload.conversation_id,
                user.id,
                include_messages=False,
            )
            if conv is None:
                raise NotFoundError("Conversation not found")
            recent = await self.repo.list_recent_messages(
                conv.id,
                user.id,
                limit=history_limit,
            )
        else:
            conv = AssistantConversation(
                user_id=user.id,
                title=_derive_title(payload.question, payload.title),
                is_archived=False,
                context_summary={},
            )
            await self.repo.add(conv)

        # Conversations created from the UI start with a placeholder title. Replace it
        # with a short version of the first prompt once the user actually starts chatting.
        if conv.title == "Financial Assistant Chat" and not recent:
            conv.title = _derive_title(payload.question)

        history_messages: list[dict[str, Any]] = [
            {
                "role": msg.role.value,
                "content": msg.content,
            }
            for msg in recent
            if msg.role in (MessageRole.USER, MessageRole.ASSISTANT)
        ]

        user_msg = AssistantMessage(
            conversation_id=conv.id,
            user_id=user.id,
            role=MessageRole.USER,
            content=payload.question.strip(),
        )
        await self.repo.add_message(user_msg)

        agent_resp = await self.agent_service.ask(
            user,
            AgentQuestionRequest(
                question=payload.question,
                max_steps=payload.max_steps,
                include_trace=payload.include_trace,
            ),
            history_messages=history_messages,
            context_summary=dict(conv.context_summary) if conv.context_summary else None,
            now=now,
        )

        assistant_msg = AssistantMessage(
            conversation_id=conv.id,
            user_id=user.id,
            role=MessageRole.ASSISTANT,
            content=agent_resp.answer,
            intent=agent_resp.intent,
            grounded=agent_resp.grounded,
            confidence=agent_resp.confidence,
            needs_clarification=agent_resp.needs_clarification,
            clarification_questions=agent_resp.clarification_questions,
            used_tools=agent_resp.used_tools,
            sources=agent_resp.sources,
            citations=[cit.model_dump(mode="json") for cit in agent_resp.citations],
            warnings=agent_resp.warnings,
            trace=[item.model_dump(mode="json") for item in agent_resp.trace],
            input_tokens=agent_resp.token_usage.input_tokens,
            output_tokens=agent_resp.token_usage.output_tokens,
            total_tokens=agent_resp.token_usage.total_tokens,
        )
        await self.repo.add_message(assistant_msg)

        conv.last_message_at = now or datetime.now(UTC)
        prior_turns = int(conv.context_summary.get("turn_count", 0))
        conv.context_summary = {
            "turn_count": prior_turns + 1,
            "last_question": payload.question.strip()[:240],
            "last_intent": agent_resp.intent,
            "last_used_tools": agent_resp.used_tools,
            "needs_clarification": agent_resp.needs_clarification,
        }
        await self.repo.flush()

        response = ConversationTurnResponse(
            conversation_id=conv.id,
            conversation_title=conv.title,
            history_turns_used=len(history_messages),
            user_message=_serialize_message(user_msg),
            assistant_message=_serialize_message(assistant_msg),
            agent_response=agent_resp,
        )
        await self.session.commit()
        return response
