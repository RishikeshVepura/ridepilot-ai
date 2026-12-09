"""Execute validated model tools against trusted chat and ride state."""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from langfuse import get_client
from sqlalchemy.ext.asyncio import AsyncSession

from agent.types import ToolExecution
from integrations.http_client import ToolError, booking_client
from infra.stream_publisher import StreamPublisher
from repositories.chat_repository import ChatRepository
from tools.context import RideTurnContext
from tools.registry import execute_tool, validate_tool_call

logger = logging.getLogger("ai-service.agent.tools")

# Only calls that do not create or change backend state can be repeated without
# an idempotency key. The other tools return an uncertain outcome after a
# transport failure rather than risking a duplicate booking or confirmation.
RETRY_SAFE_TOOLS = frozenset({"get_booking_events"})
MAX_ATTEMPTS = 3


class ToolExecutor:
    """Own retry policy, human-input pauses, approval gate, and chat links."""

    def __init__(
        self,
        ride_turn_context: RideTurnContext,
        db: AsyncSession,
        publisher: StreamPublisher,
    ) -> None:
        self.ride_turn_context = ride_turn_context
        self.db = db
        self.publisher = publisher
        self._attempt_callback: Callable[..., Awaitable[None]] | None = None

    def set_attempt_callback(
        self, callback: Callable[..., Awaitable[None]] | None
    ) -> None:
        """Attach progress for the tool currently executing in the agent loop."""
        self._attempt_callback = callback

    async def _booking(self) -> dict[str, Any]:
        """Read the current booking from the authoritative Booking Service."""
        if self.ride_turn_context.booking_id is None:
            raise ValueError("there is no active booking")
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return await booking_client.request(
                    "get_booking", "GET",
                    f"/bookings/{self.ride_turn_context.booking_id}",
                )
            except ToolError as exc:
                if exc.failure_kind != "transient" or attempt == MAX_ATTEMPTS:
                    if exc.failure_kind == "transient" and self._attempt_callback is not None:
                        await self._attempt_callback(
                            "failed", attempt=attempt, max_attempts=MAX_ATTEMPTS,
                            last_attempt={
                                "number": attempt, "status": "failed",
                                "detail": "The booking service is temporarily unavailable",
                            },
                        )
                    raise
                if self._attempt_callback is not None:
                    await self._attempt_callback(
                        "retrying", attempt=attempt + 1, max_attempts=MAX_ATTEMPTS,
                        last_attempt={
                            "number": attempt, "status": "failed",
                            "detail": "The booking service is temporarily unavailable",
                        },
                    )
                await asyncio.sleep(0.25 * 2 ** (attempt - 1))
                if self._attempt_callback is not None:
                    await self._attempt_callback(
                        "in_progress", attempt=attempt + 1,
                        max_attempts=MAX_ATTEMPTS,
                    )
        raise RuntimeError("unreachable")

    async def _confirm_booking(self) -> ToolExecution:
        """Pause on a verified offer before any provider confirmation."""
        from services.approval_service import ApprovalError, ApprovalService

        try:
            booking = await self._booking()
            approval_service = ApprovalService(self.db)
            event = await approval_service.create_pending(
                chat_session_id=self.ride_turn_context.chat_session_id,
                user_id=self.ride_turn_context.user_id,
                booking=booking,
            )
            return ToolExecution(
                {"success": True, "tool": "confirm_booking"},
                approval_event=event,
            )
        except ToolError as exc:
            return ToolExecution(
                {
                    "success": False,
                    "tool": "confirm_booking",
                    "error": exc.message,
                    "failure_kind": exc.failure_kind,
                    "status_code": exc.status_code,
                }
            )
        except (ApprovalError, ValueError) as exc:
            return ToolExecution(
                {
                    "success": False,
                    "tool": "confirm_booking",
                    "error": str(exc),
                    "failure_kind": "business",
                }
            )

    async def _remember_link(self, name: str, result: dict[str, Any]) -> None:
        """Persist only AI-owned chat links revealed by successful backend calls."""
        data = result.get("data")
        if not isinstance(data, dict):
            return
        new_id = data.get("id")
        if name == "create_quote_session" and new_id:
            self.ride_turn_context = replace(
                self.ride_turn_context, quote_session_id=uuid.UUID(str(new_id))
            )
            link = {"quote_session_id": self.ride_turn_context.quote_session_id}
        elif name == "create_booking" and new_id:
            self.ride_turn_context = replace(
                self.ride_turn_context, booking_id=uuid.UUID(str(new_id))
            )
            link = {"booking_id": self.ride_turn_context.booking_id}
        else:
            return
        chat = await ChatRepository(self.db).get_chat_session(
            self.ride_turn_context.chat_session_id
        )
        if chat is not None:
            await ChatRepository(self.db).update_session_links(chat, **link)

    async def _publish(self, name: str, result: dict[str, Any]) -> None:
        """Send successful ride-state changes to the session's existing SSE bus."""
        data = result.get("data") or {}
        ride_turn_context = self.ride_turn_context
        if name == "fetch_quotes":
            await self.publisher.push_quote_snapshot(
                ride_turn_context.user_id, ride_turn_context.chat_session_id,
                data.get("quotes") or [],
            )
        elif name == "create_quote_session":
            await self.publisher.push_route_map(
                ride_turn_context.user_id, ride_turn_context.chat_session_id,
                data,
            )
        elif name == "create_booking":
            await self.publisher.push_booking_created(
                ride_turn_context.user_id, ride_turn_context.chat_session_id,
                data.get("id"),
            )

    async def __call__(
        self, name: str, arguments: dict[str, Any]
    ) -> ToolExecution:
        """Validate, execute, and retry only provably repeatable calls."""
        try:
            validate_tool_call(name, arguments, self.ride_turn_context)
        except ValueError as exc:
            return ToolExecution(
                {
                    "success": False,
                    "tool": name,
                    "error": str(exc),
                    "failure_kind": "invalid_request",
                }
            )
        if name == "request_human_input":
            question = arguments["question"].strip()
            with get_client().start_as_current_observation(
                as_type="tool",
                name=name,
                input={"chat_session_id": str(self.ride_turn_context.chat_session_id)},
            ) as observation:
                result = {"success": True, "data": {"question": question}}
                observation.update(output=result)
                return ToolExecution(result, awaiting_input=True)
        if name == "confirm_booking":
            with get_client().start_as_current_observation(
                as_type="tool",
                name=name,
                input={"chat_session_id": str(self.ride_turn_context.chat_session_id)},
            ) as observation:
                execution = await self._confirm_booking()
                observation.update(output=execution.result)
                return execution

        with get_client().start_as_current_observation(
            as_type="tool",
            name=name,
            input={
                "arguments": arguments,
                "chat_session_id": str(self.ride_turn_context.chat_session_id),
            },
        ) as observation:
            result: dict[str, Any] = {}
            for attempt in range(1, MAX_ATTEMPTS + 1):
                try:
                    result = await execute_tool(name, arguments, self.ride_turn_context)
                except Exception:
                    logger.exception("tool %s raised unexpectedly", name)
                    result = {
                        "success": False,
                        "tool": name,
                        "error": "backend operation failed",
                        "failure_kind": "transient",
                    }
                if result.get("success"):
                    break
                transient = result.get("failure_kind") == "transient" or (
                    result.get("status_code") in {429, 502, 503, 504}
                )
                if not transient:
                    break
                if name not in RETRY_SAFE_TOOLS:
                    result = {
                        "success": False,
                        "tool": name,
                        "error": (
                            "the action's outcome is uncertain; "
                            "check its status before retrying"
                        ),
                        "failure_kind": "uncertain",
                    }
                    break
                if attempt < MAX_ATTEMPTS:
                    if self._attempt_callback is not None:
                        await self._attempt_callback(
                            "retrying",
                            attempt=attempt + 1,
                            max_attempts=MAX_ATTEMPTS,
                            last_attempt={
                                "number": attempt,
                                "status": "failed",
                                "detail": "The booking service is temporarily unavailable",
                            },
                        )
                    delay = min(0.25 * 2 ** (attempt - 1), 1.0)
                    await asyncio.sleep(delay + random.uniform(0, 0.1))
                    if self._attempt_callback is not None:
                        await self._attempt_callback(
                            "in_progress", attempt=attempt + 1,
                            max_attempts=MAX_ATTEMPTS,
                        )
            if (
                not result.get("success")
                and name in RETRY_SAFE_TOOLS
                and transient
                and self._attempt_callback is not None
            ):
                await self._attempt_callback(
                    "failed",
                    attempt=attempt,
                    max_attempts=MAX_ATTEMPTS,
                    last_attempt={
                        "number": attempt,
                        "status": "failed",
                        "detail": "The booking service is temporarily unavailable",
                    },
                )
            if result.get("success"):
                try:
                    await self._remember_link(name, result)
                    await self._publish(name, result)
                except Exception:
                    # The backend action already succeeded. Reporting a tool
                    # failure here could prompt a duplicate state change.
                    logger.exception("post-tool chat update failed for %s", name)
            observation.update(
                output=result,
                metadata={
                    "attempts": attempt,
                    "failure_kind": result.get("failure_kind"),
                },
            )
            return ToolExecution(result)
