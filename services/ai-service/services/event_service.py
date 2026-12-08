"""Route booking lifecycle events to the user's session stream and chat history."""

from __future__ import annotations

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from infra.stream_publisher import StreamPublisher
from models.chat_models import MessageRole
from repositories.chat_repository import ChatRepository
from schemas.event_schemas import BookingEventEnvelope
from services.booking_notifications import decide_booking_notification

logger = logging.getLogger("ai-service.events")


class EventService:
    """Routes validated background events into per-session SSE streams."""

    def __init__(self, publisher: StreamPublisher) -> None:
        """Wire the service to its stream publisher.

        Args:
            publisher: Used to push server-initiated SSE events to sessions.
        """
        self.publisher = publisher

    async def handle_booking_event(
        self, event: BookingEventEnvelope, db: AsyncSession
    ) -> None:
        """Route a booking lifecycle event into the session stream (Requirement 6.3).

        Pushes a ``booking_update`` with the resulting status, and for key ride
        milestones additionally pushes a spoken ``ride_status`` event and persists
        its message.

        A None ``chat_session_id`` is a no-op: there is no stream to route to.
        """
        if event.chat_session_id is None:
            return

        booking_id = str(event.booking_id)
        decision = decide_booking_notification(event.event_type, event.status)

        if decision.booking_update:
            await self.publisher.push_booking_update(
                event.user_id, event.chat_session_id, booking_id, decision.status
            )

        if decision.spoken_message is not None:
            await self.publisher.push_ride_status(
                event.user_id,
                event.chat_session_id,
                booking_id,
                decision.spoken_message,
            )
            await self._persist_spoken_message(
                db, event.chat_session_id, decision.spoken_message
            )

    async def _persist_spoken_message(
        self, db: AsyncSession, chat_session_id: uuid.UUID, message: str
    ) -> None:
        """Persist a spoken assistant message to chat history, best-effort.

        Keeping the spoken notification in the conversation record (as an
        assistant message) keeps history consistent with what the user heard.
        This is AI-owned chat state, not ride state, so it respects the
        tool-calling boundary (Requirement 9.1).

        The chat session is verified to exist first so a stale/unknown id does not
        raise a foreign-key error; any persistence failure is logged and swallowed
        so a history hiccup never prevents the live SSE push that already went out.
        """
        try:
            repo = ChatRepository(db)
            chat_session = await repo.get_chat_session(chat_session_id)
            if chat_session is None:
                logger.warning(
                    "Skipping spoken-message persistence: chat session %s not found",
                    chat_session_id,
                )
                return
            await repo.add_message(chat_session_id, MessageRole.ASSISTANT, message)
        except Exception:  # noqa: BLE001 - never fail the event on a history write
            logger.exception(
                "Failed to persist spoken message for chat session %s",
                chat_session_id,
            )
