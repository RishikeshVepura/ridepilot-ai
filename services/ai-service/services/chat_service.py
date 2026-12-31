"""Prepare, run, and persist one model-driven chat turn."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from langfuse import get_client, propagate_attributes
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.loop import AgentLoop, MODEL_ERROR_REPLY
from agent.location_steering import NearbySearchStaleHandler
from agent.steering import SteerHandlers, SteerTurn, TurnSteerInbox, keep_claims_alive
from agent.messages import build_messages
from agent.ride_state import build_ride_state_block
from agent.tool_executor import ToolExecutor
from agent.types import RequiredHumanInput, TurnInput, TurnOutcome, TurnResult
from core.llm_config import load_llm_settings
from core.obs import truncate
from infra.stream_publisher import StreamPublisher
from integrations.geoapify_client import GeoapifyClient
from models.chat_models import MessageRole
from models.trip_location_models import TripLocations
from repositories.chat_repository import ChatRepository
from repositories.agent_steer_repository import AgentSteerRepository
from repositories.trip_location_repository import InvalidTransition, StaleVersion, TripLocationRepository
from schemas.chat_schemas import ChatMessageRequest, ConversationContext
from tools.context import RideTurnContext
from tools.location import required_trip_confirmation
from tools.registry import TOOL_SCHEMAS
from services.location_service import LocationService
from services.trip_location_action_service import TripLocationActionService

logger = logging.getLogger("ai-service.chat")
steer_inbox = TurnSteerInbox()


@dataclass(frozen=True)
class PreparedChatTurn:
    """State prepared before streaming starts so lookup errors remain HTTP errors."""

    chat_session_id: uuid.UUID
    is_new_session: bool
    context: ConversationContext
    user_message: str | None
    ride_turn_context: RideTurnContext
    backend_event: str | None = None
    is_action_turn: bool = False
    turn_id: uuid.UUID | None = None
    required_human_input: RequiredHumanInput | None = None


class ChatService:
    """Coordinate chat persistence and reply generation for one user turn."""

    def __init__(
        self,
        publisher: StreamPublisher,
        session_factory: async_sessionmaker[AsyncSession],
        steer_handlers: SteerHandlers | None = None,
    ) -> None:
        self.publisher = publisher
        self.session_factory = session_factory
        self.location_service = LocationService(session_factory, GeoapifyClient())
        self.steer_handlers = steer_handlers or SteerHandlers()
        if "location_nearby_search_stale" not in self.steer_handlers.event_types:
            self.steer_handlers.register(
                "location_nearby_search_stale", NearbySearchStaleHandler(),
            )
        self.steer_repository = AgentSteerRepository(session_factory)
        self.action_service = TripLocationActionService(session_factory)
        self._action_tasks: set[asyncio.Task[None]] = set()

    async def notify_steer(
        self, chat_session_id: uuid.UUID, event_id: int,
    ) -> asyncio.Future[bool]:
        """Signal a local turn; the receipt resolves after delivery or closure."""
        return await steer_inbox.notify(chat_session_id, event_id)

    async def prepare_turn(
        self, request: ChatMessageRequest, db: AsyncSession
    ) -> PreparedChatTurn:
        """Resolve the session, load prior context, and save the new user message.

        A missing or foreign session fails before the response stream begins.
        """
        repo = ChatRepository(db)
        session_id = request.chat_session_id
        if session_id is None:
            session_id = await self.action_service.create_session(request.user_id)
        chat_session = await repo.get_or_create_session(
            request.user_id, session_id
        )

        # Load history before saving this message; build_messages appends the
        # current message exactly once.
        context = await repo.load_context(chat_session.id)
        user_message = await repo.add_message(
            chat_session.id, MessageRole.USER, request.message
        )

        # Rebuild this for each message from its location and the session's saved
        # ride links. Model-generated arguments supply none of these IDs.
        ride_turn_context = RideTurnContext(
            user_id=request.user_id,
            chat_session_id=chat_session.id,
            quote_session_id=context.quote_session_id,
            booking_id=context.booking_id,
            pickup_lat=request.location.lat if request.location else None,
            pickup_lng=request.location.lng if request.location else None,
            user_message_id=user_message.id,
            user_message=request.message,
        )
        return PreparedChatTurn(
            chat_session_id=chat_session.id,
            is_new_session=request.chat_session_id is None,
            context=context,
            user_message=request.message,
            ride_turn_context=ride_turn_context,
        )

    async def prepare_action_turn(
        self, chat_session_id: uuid.UUID, user_id: str,
        backend_event: str | None, turn_id: uuid.UUID,
        *, required_human_input: RequiredHumanInput | None = None,
    ) -> PreparedChatTurn:
        """Load current history without inserting a synthetic rider message."""
        async with self.session_factory() as db:
            repo = ChatRepository(db)
            chat = await repo.get_or_create_session(user_id, chat_session_id)
            context = await repo.load_context(chat.id)
        return PreparedChatTurn(
            chat_session_id=chat_session_id,
            is_new_session=False,
            context=context,
            user_message=None,
            ride_turn_context=RideTurnContext(
                user_id=user_id, chat_session_id=chat_session_id,
                quote_session_id=context.quote_session_id,
                booking_id=context.booking_id,
            ),
            backend_event=backend_event or (
                "A saved pickup or drop-off UI action requires a follow-up. "
                "Continue using the current backend-provided ride state."
            ),
            is_action_turn=True,
            turn_id=turn_id,
            required_human_input=required_human_input,
        )

    def _track_action_task(self, task: asyncio.Task[None]) -> None:
        self._action_tasks.add(task)
        task.add_done_callback(self._action_tasks.discard)

    @staticmethod
    def _action_event(action: dict[str, Any], snapshot: dict[str, Any]) -> str | None:
        action_type = action["type"]
        payload = action.get("request_payload") or {}
        if action_type in {"select_candidate", "select_replacement_candidate"}:
            role = payload.get("role")
            point = snapshot.get(role, {}) if role in {"pickup", "dropoff"} else {}
            return (
                f"The rider selected the {role} candidate card in the browser: "
                f"{point.get('label') or 'a saved point'}. The selection is already "
                "saved. Review the current pickup and drop-off state and decide "
                "what to ask or do next. Do not select another candidate for them."
            )
        if action_type == "confirm_pickup_dropoff":
            return (
                "The rider confirmed the saved pickup and drop-off in the "
                "browser. Both points are already confirmed in backend state. "
                "Continue the ride request using that saved state."
            )
        return None

    async def start_location_action_turn(
        self, chat_session_id: uuid.UUID, user_id: str, action_id: uuid.UUID,
        *, resume: bool = False,
    ) -> asyncio.Queue[dict[str, Any]] | None:
        """Claim one continuation and run it independently of its SSE reader."""
        action = await self.action_service.claim_continuation(
            chat_session_id, user_id, action_id, resume=resume,
        )
        if action is None:
            return None
        turn_id = uuid.UUID(action["turn_id"])
        try:
            snapshot = await self.location_service.get_snapshot(chat_session_id, user_id)
            backend_event = self._action_event(action, snapshot)
            required_input = None
            if action["type"] in {"select_candidate", "select_replacement_candidate"}:
                if snapshot["version"] != action["result_version"]:
                    raise StaleVersion(snapshot["version"])
                required_input = required_trip_confirmation(snapshot)
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            task = asyncio.create_task(self._run_location_action_turn(
                chat_session_id, user_id, action_id, turn_id, backend_event, queue,
                required_human_input=required_input,
            ))
            self._track_action_task(task)
            return queue
        except Exception:
            await self.action_service.finish_continuation(
                chat_session_id, action_id, turn_id,
                success=False, message_id=None, retry_safe=True,
            )
            raise

    async def _run_location_action_turn(
        self, chat_session_id: uuid.UUID, user_id: str, action_id: uuid.UUID,
        turn_id: uuid.UUID, backend_event: str | None,
        queue: asyncio.Queue[dict[str, Any]],
        *, required_human_input: RequiredHumanInput | None = None,
    ) -> None:
        tool_started = False
        finished = False
        reply_message_id: uuid.UUID | None = None

        async def on_finished(
            result: TurnResult, message_id: uuid.UUID | None,
        ) -> None:
            nonlocal finished, reply_message_id
            success = result.outcome in {
                TurnOutcome.COMPLETED, TurnOutcome.AWAITING_INPUT,
                TurnOutcome.AWAITING_APPROVAL, TurnOutcome.APPROVAL_DENIED,
            }
            await self.action_service.finish_continuation(
                chat_session_id, action_id, turn_id,
                success=success, message_id=message_id,
                retry_safe=not tool_started,
            )
            reply_message_id = message_id
            finished = True

        try:
            prepared = await self.prepare_action_turn(
                chat_session_id, user_id, backend_event, turn_id,
                required_human_input=required_human_input,
            )
            async for item in self.stream_reply(prepared, on_finished=on_finished):
                event = item if isinstance(item, dict) else {
                    "type": "token", "content": item,
                    "turn_id": str(turn_id),
                    "message_id": str(reply_message_id) if reply_message_id else None,
                }
                if (event.get("type") == "agent_step"
                        and event.get("kind") == "tool"
                        and event.get("status") == "in_progress"):
                    tool_started = True
                queue.put_nowait(event)
                await self.publisher.push_agent_event(user_id, chat_session_id, event)
        except Exception:
            logger.exception("location action continuation failed")
            if not finished:
                await self.action_service.finish_continuation(
                    chat_session_id, action_id, turn_id,
                    success=False, message_id=None, retry_safe=not tool_started,
                )
            queue.put_nowait({"type": "agent_error", "message": "Agent reply failed"})
        finally:
            queue.put_nowait({"type": "done"})

    async def deliver_location_steer(
        self, chat_session_id: uuid.UUID, user_id: str,
        action_id: uuid.UUID, event_id: int,
    ) -> None:
        """Use the active turn when possible; otherwise start an action turn."""
        receipt = await self.notify_steer(chat_session_id, event_id)

        async def follow_delivery() -> None:
            try:
                delivered = await receipt
                if delivered:
                    await self.action_service.mark_steer_delivered(
                        chat_session_id, action_id,
                    )
                    return
                status = await self.steer_repository.get_status(event_id)
                if status in {"COMPLETED", "SUPERSEDED"}:
                    await self.action_service.mark_steer_delivered(
                        chat_session_id, action_id,
                    )
                    return
                if status != "PENDING":
                    return
                snapshot = await self.location_service.get_snapshot(
                    chat_session_id, user_id,
                )
                if snapshot["dropoff"]["status"] != "NEEDS_REFRESH":
                    await self.steer_repository.supersede_pending(event_id)
                    await self.action_service.mark_steer_delivered(
                        chat_session_id, action_id,
                    )
                    return
                await self.start_location_action_turn(
                    chat_session_id, user_id, action_id,
                )
            except Exception:
                logger.exception("location steer delivery failed")
                await self.action_service.fail_pending_continuation(
                    chat_session_id, action_id,
                )

        self._track_action_task(asyncio.create_task(follow_delivery()))

    async def stream_reply(
        self, turn: PreparedChatTurn,
        on_finished: Callable[[TurnResult, uuid.UUID | None], Awaitable[None]] | None = None,
    ) -> AsyncIterator[str | dict[str, Any]]:
        """Run the turn and yield its browser event followed by visible reply."""
        # The stream can outlive the request-scoped database dependency.
        async with self.session_factory() as db:
            location_snapshot = await self.location_service.get_snapshot(
                turn.chat_session_id, turn.ride_turn_context.user_id
            )
            async with self.session_factory() as location_db:
                draft = await location_db.get(TripLocations, turn.chat_session_id)
                active_quote = (
                    draft.quote_session_id if draft is not None
                    and draft.version == location_snapshot["version"]
                    and draft.status == "CONFIRMED" else None
                )
                replacement = (
                    TripLocationRepository.current_replacement_options(draft)
                    if draft is not None and draft.version == location_snapshot["version"] else None
                )
            ride_turn_context = replace(
                turn.ride_turn_context,
                location_version=location_snapshot["version"],
                quote_session_id=active_quote,
            )
            ride_state = await build_ride_state_block(
                ride_turn_context, location_snapshot
            )
            if replacement and replacement.get("needed_detail") and turn.context.messages:
                last_message = turn.context.messages[-1]
                if (last_message.role == MessageRole.ASSISTANT.value
                        and replacement.get("question_id") == str(last_message.id)):
                    ride_state += (
                        f"\n- A replacement {replacement['role']} search is waiting for the rider's city. "
                        "If this message answers that question, call provide_location_detail with "
                        "the answer exactly as written. The original street or place is saved."
                    )
            messages = build_messages(
                turn.context, turn.user_message, ride_state,
                backend_event=turn.backend_event,
            )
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
            executor = ToolExecutor(
                ride_turn_context, db, self.publisher, self.location_service
            )
            steer_turn = SteerTurn(
                self.steer_repository, self.steer_handlers,
                turn.chat_session_id, executor,
            )
            steer_signal = await steer_inbox.register(turn.chat_session_id)
            heartbeat = asyncio.create_task(keep_claims_alive(steer_turn))
            try:
                activity_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

                async def on_activity(event: dict[str, Any]) -> None:
                    activity_queue.put_nowait(event)

                loop = AgentLoop(
                    load_llm_settings(),
                    tool_schemas=TOOL_SCHEMAS,
                    execute_tool=executor,
                    on_activity=on_activity,
                    take_steer=steer_turn.take_steer,
                    before_model_call=steer_turn.mark_model_start,
                    turn_id=str(turn.turn_id or uuid.uuid4()),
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
                        task = asyncio.create_task(loop.run(TurnInput(
                            messages, required_human_input=turn.required_human_input,
                        )))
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
                if turn.is_action_turn and result.reply.strip():
                    latest = await self.location_service.get_snapshot(
                        turn.chat_session_id, ride_turn_context.user_id,
                    )
                    if latest["version"] != executor.location_version:
                        result = TurnResult(
                            "Pickup or drop-off changed while I was replying. "
                            "Please review the latest points.",
                            TurnOutcome.TOOL_FAILED,
                        )
                saved_message_id: uuid.UUID | None = None
                if result.reply.strip():
                    if result.outcome == TurnOutcome.AWAITING_INPUT and result.input_purpose:
                        try:
                            saved_message_id = await self.location_service.save_agent_question(
                                turn.chat_session_id, ride_turn_context.user_id,
                                result.reply, purpose=result.input_purpose,
                                role=result.input_role,
                                expected_version=(
                                    result.question_location_version
                                    if result.question_location_version is not None
                                    else executor.location_version
                                ),
                                replacement_search_id=executor.replacement_search_id_for_question,
                            )
                            if (result.input_purpose == "candidate_selection"
                                    and executor.replacement_search_id_for_question is not None):
                                snapshot = await self.location_service.get_snapshot(
                                    turn.chat_session_id, ride_turn_context.user_id,
                                )
                                await self.publisher.push_trip_locations(
                                    ride_turn_context.user_id, turn.chat_session_id, snapshot,
                                )
                        except (StaleVersion, InvalidTransition) as exc:
                            logger.warning("Location question could not be saved: %s", truncate({
                                "chat_session_id": str(turn.chat_session_id),
                                "purpose": result.input_purpose,
                                "role": result.input_role,
                                "expected_version": executor.location_version,
                                "current_version": exc.current_version
                                if isinstance(exc, StaleVersion) else None,
                                "error_type": type(exc).__name__,
                                "reason": str(exc),
                            }))
                            result = TurnResult(
                                "Your pickup or drop-off changed. Please review the latest points and try again.",
                                TurnOutcome.TOOL_FAILED,
                            )
                            saved = await ChatRepository(db).add_message(
                                turn.chat_session_id, MessageRole.ASSISTANT, result.reply
                            )
                            saved_message_id = saved.id
                    else:
                        saved = await ChatRepository(db).add_message(
                            turn.chat_session_id, MessageRole.ASSISTANT, result.reply
                        )
                        saved_message_id = saved.id
                finished = await steer_turn.finish(persisted=result.outcome not in {
                    TurnOutcome.MODEL_FAILED, TurnOutcome.BUDGET_EXHAUSTED,
                    TurnOutcome.STEER_DEFERRED,
                })
                for event_id, delivered in finished.items():
                    await steer_inbox.resolve(
                        turn.chat_session_id, event_id, delivered=delivered,
                    )
                if on_finished is not None:
                    await on_finished(result, saved_message_id)
                if result.approval_event is not None:
                    yield result.approval_event
                if result.reply.strip():
                    yield result.reply
                logger.info(
                    "chat turn finished: session=%s outcome=%s",
                    turn.chat_session_id,
                    result.outcome.value,
                )
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
                abandoned = await steer_turn.finish(persisted=False)
                for event_id in abandoned:
                    await steer_inbox.resolve(
                        turn.chat_session_id, event_id, delivered=False,
                    )
                await steer_inbox.close(turn.chat_session_id, steer_signal)
