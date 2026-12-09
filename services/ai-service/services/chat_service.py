"""Prepare, run, and persist one model-driven chat turn."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from langfuse import get_client, propagate_attributes
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.loop import AgentLoop, MODEL_ERROR_REPLY
from agent.messages import build_messages
from agent.ride_state import build_ride_state_block
from agent.tool_executor import ToolExecutor
from agent.types import TurnInput, TurnOutcome, TurnResult
from core.llm_config import load_llm_settings
from infra.stream_publisher import StreamPublisher
from models.chat_models import MessageRole
from repositories.chat_repository import ChatRepository
from schemas.chat_schemas import ChatMessageRequest, ConversationContext
from tools.context import RideTurnContext
from tools.registry import TOOL_SCHEMAS

logger = logging.getLogger("ai-service.chat")


@dataclass(frozen=True)
class PreparedChatTurn:
    """State prepared before streaming starts so lookup errors remain HTTP errors."""

    chat_session_id: uuid.UUID
    is_new_session: bool
    context: ConversationContext
    user_message: str
    ride_turn_context: RideTurnContext


class ChatService:
    """Coordinate chat persistence and reply generation for one user turn."""

    def __init__(
        self,
        publisher: StreamPublisher,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self.publisher = publisher
        self.session_factory = session_factory

    async def prepare_turn(
        self, request: ChatMessageRequest, db: AsyncSession
    ) -> PreparedChatTurn:
        """Resolve the session, load prior context, and save the new user message.

        A missing or foreign session fails before the response stream begins.
        """
        repo = ChatRepository(db)
        chat_session = await repo.get_or_create_session(
            request.user_id, request.chat_session_id
        )

        # Load history before saving this message; build_messages appends the
        # current message exactly once.
        context = await repo.load_context(chat_session.id)
        await repo.add_message(chat_session.id, MessageRole.USER, request.message)

        # Rebuild this for each message from its location and the session's saved
        # ride links. Model-generated arguments supply none of these IDs.
        ride_turn_context = RideTurnContext(
            user_id=request.user_id,
            chat_session_id=chat_session.id,
            quote_session_id=context.quote_session_id,
            booking_id=context.booking_id,
            pickup_lat=request.location.lat if request.location else None,
            pickup_lng=request.location.lng if request.location else None,
        )
        return PreparedChatTurn(
            chat_session_id=chat_session.id,
            is_new_session=request.chat_session_id is None,
            context=context,
            user_message=request.message,
            ride_turn_context=ride_turn_context,
        )

    async def stream_reply(
        self, turn: PreparedChatTurn
    ) -> AsyncIterator[str | dict[str, Any]]:
        """Run the turn and yield its browser event followed by visible reply."""
        # The stream can outlive the request-scoped database dependency.
        async with self.session_factory() as db:
            ride_state = await build_ride_state_block(turn.ride_turn_context)
            messages = build_messages(turn.context, turn.user_message, ride_state)
            decision: dict[str, Any] | None = None
            if turn.ride_turn_context.booking_id is not None:
                from services.approval_service import ApprovalService

                decision = await ApprovalService(db).latest_decision(
                    chat_session_id=turn.chat_session_id,
                    user_id=turn.ride_turn_context.user_id,
                    booking_id=turn.ride_turn_context.booking_id,
                )
                if decision is not None:
                    # The model sees the recorded decision but never its token.
                    messages.insert(
                        -1,
                        {
                            "role": "system",
                            "content": (
                                "Latest human approval decision for this booking: "
                                f"{decision['status']}. "
                                f"Request id: {decision['request_id']}."
                            ),
                        },
                    )
            executor = ToolExecutor(turn.ride_turn_context, db, self.publisher)
            activity_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

            async def on_activity(event: dict[str, Any]) -> None:
                activity_queue.put_nowait(event)

            loop = AgentLoop(
                load_llm_settings(),
                tool_schemas=TOOL_SCHEMAS,
                execute_tool=executor,
                on_activity=on_activity,
                turn_id=str(uuid.uuid4()),
            )
            with get_client().start_as_current_observation(
                as_type="agent",
                name="ridepilot.ai-turn",
                input=turn.user_message,
                metadata={
                    "model": loop.settings.model,
                    "provider": loop.settings.provider,
                },
            ) as observation:
                with propagate_attributes(
                    user_id=turn.ride_turn_context.user_id,
                    session_id=str(turn.chat_session_id),
                    trace_name="ridepilot.ai-turn",
                    tags=["ridepilot", loop.settings.provider],
                ):
                    task = asyncio.create_task(loop.run(TurnInput(messages)))
                    try:
                        while True:
                            if task.done() and activity_queue.empty():
                                break
                            next_event = asyncio.create_task(activity_queue.get())
                            done, _ = await asyncio.wait(
                                {task, next_event},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if next_event in done:
                                yield next_event.result()
                            else:
                                next_event.cancel()
                                await asyncio.gather(next_event, return_exceptions=True)
                        try:
                            result = await task
                        except Exception:
                            logger.exception("agent turn stopped unexpectedly")
                            result = TurnResult(MODEL_ERROR_REPLY, TurnOutcome.MODEL_FAILED)
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                    if (
                        decision is not None
                        and decision["status"] == "DENIED"
                        and result.outcome == TurnOutcome.COMPLETED
                    ):
                        result = TurnResult(result.reply, TurnOutcome.APPROVAL_DENIED)
                    observation.update(
                        output=result.reply,
                        metadata={
                            "model": loop.settings.model,
                            "provider": loop.settings.provider,
                            "outcome": result.outcome.value,
                        },
                    )
            if result.reply.strip():
                await ChatRepository(db).add_message(
                    turn.chat_session_id, MessageRole.ASSISTANT, result.reply
                )
            if result.approval_event is not None:
                yield result.approval_event
            if result.reply.strip():
                yield result.reply
            logger.info(
                "chat turn finished: session=%s outcome=%s",
                turn.chat_session_id,
                result.outcome.value,
            )
