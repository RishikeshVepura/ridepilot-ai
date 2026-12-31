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
from models.chat_models import ChatSession
from models.trip_location_models import TripLocations
from repositories.trip_location_repository import StateMissing, TripLocationRepository
from services.location_service import LocationService
from tools.context import RideTurnContext
from tools.location import (
    LOCATION_TOOL_NAMES, compact_search_location_result, required_trip_confirmation,
    run_location_tool,
)
from tools.quote import create_quote_session
from tools.registry import execute_tool, validate_tool_call

logger = logging.getLogger("ai-service.agent.tools")

# Only calls that do not create or change backend state can be repeated without
# an idempotency key. The other tools return an uncertain outcome after a
# transport failure rather than risking a duplicate booking or confirmation.
RETRY_SAFE_TOOLS = frozenset({"get_booking_events"})
MAX_ATTEMPTS = 3
LOCATION_TRACE_ARGUMENTS = frozenset({
    "role", "query", "stated_locality", "kind", "answer", "option_number",
})


class ToolExecutor:
    """Own retry policy, human-input pauses, approval gate, and chat links."""

    def __init__(
        self,
        ride_turn_context: RideTurnContext,
        db: AsyncSession,
        publisher: StreamPublisher,
        location_service: LocationService | None = None,
    ) -> None:
        self.ride_turn_context = ride_turn_context
        self.db = db
        self.publisher = publisher
        self.location_service = location_service
        self.location_version = ride_turn_context.location_version
        self.replacement_search_id_for_question: str | None = None
        self._replacement_options: dict[str, Any] | None = None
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

    async def _record_booking(self, booking_id: uuid.UUID) -> bool:
        """Link a staged booking only while its originating quote is current."""
        context = self.ride_turn_context
        chat_id, user_id = context.chat_session_id, context.user_id
        sessions = self.location_service.session_factory
        async with sessions() as session, session.begin():
            row = await TripLocationRepository(session).get_owned(chat_id, user_id, for_update=True)
            if not self._matches_current_quote(row):
                return False
            chat = await session.get(ChatSession, chat_id)
            chat.booking_id = booking_id
        self.ride_turn_context = replace(context, booking_id=booking_id)
        try:
            async with sessions() as session, session.begin():
                row = await TripLocationRepository(session).get_owned(chat_id, user_id, for_update=True)
                chat = await session.get(ChatSession, chat_id)
                if not self._matches_current_quote(row) or chat.booking_id != booking_id:
                    self.ride_turn_context = context
                    return False
                await self.publisher.push_booking_created(user_id, chat_id, booking_id)
        except Exception:
            logger.exception("booking state publication failed")
        return True

    async def _run_quote_tool(self, name: str, arguments: dict[str, Any]) -> ToolExecution:
        """Bind quote creation and delivery to a saved location confirmation."""
        context = self.ride_turn_context
        user_id, chat_id = context.user_id, context.chat_session_id
        creating = name == "create_quote_session"
        stale = ToolExecution({
            "success": False, "tool": name, "failure_kind": "business",
            "error": "Confirm the current pickup and drop-off before requesting quotes.",
        })
        if self.location_service is None:
            return stale
        sessions = self.location_service.session_factory
        try:
            async with sessions() as session:
                row = await TripLocationRepository(session).get_owned(chat_id, user_id)
                version = row.confirmed_version
                points = row.confirmed_pickup_dropoff
                if (row.status != "CONFIRMED" or version is None or not points
                        or row.version != self.location_version):
                    return stale
                if not creating and (
                    context.quote_session_id is None
                    or context.quote_session_id != row.quote_session_id
                ):
                    return stale
        except StateMissing:
            return stale

        if creating:
            pickup, dropoff = points["pickup"], points["dropoff"]
            result = await create_quote_session(
                user_id=user_id, chat_session_id=chat_id,
                pickup_address=pickup["label"], pickup_lat=pickup["lat"], pickup_lng=pickup["lng"],
                dropoff_address=dropoff["label"], dropoff_lat=dropoff["lat"], dropoff_lng=dropoff["lng"],
                source_locations_key=f"{chat_id}:{version}",
            )
        else:
            result = await execute_tool(name, arguments, context)
        if not result.get("success"):
            return ToolExecution(result)
        data = result["data"]
        if creating and data.get("status") == "CANCELLED":
            return stale
        quote_id = uuid.UUID(str(data["id"])) if creating else context.quote_session_id

        async with sessions() as session, session.begin():
            repo = TripLocationRepository(session)
            row = await repo.get_owned(chat_id, user_id, for_update=True)
            if row.status != "CONFIRMED" or row.confirmed_version != version:
                return stale
            if creating:
                row.quote_session_id = quote_id
                chat = await session.get(ChatSession, chat_id)
                chat.quote_session_id = quote_id
            elif row.quote_session_id != quote_id:
                return stale
            elif name == "cancel_quote_session":
                await repo.retire_quote_confirmation(row)
                self.location_version = row.version
        if name == "select_quote":
            return ToolExecution(result)
        if name == "cancel_quote_session":
            self.ride_turn_context = replace(context, quote_session_id=None)
            snapshot = await self.location_service.get_snapshot(chat_id, user_id)
            await self.publisher.push_trip_locations(user_id, chat_id, snapshot)
            return ToolExecution(result)
        if creating:
            self.ride_turn_context = replace(context, quote_session_id=quote_id)

        # Recheck under the same lock used by point edits before publishing.
        # The event also carries its confirmation version for browser filtering.
        try:
            async with sessions() as session, session.begin():
                row = await TripLocationRepository(session).get_owned(chat_id, user_id, for_update=True)
                if row.confirmed_version != version or row.quote_session_id != quote_id:
                    self.ride_turn_context = replace(context, quote_session_id=None)
                    return stale
                if creating:
                    await self.publisher.push_route_map(
                        user_id, chat_id, data, confirmed_version=version,
                    )
                else:
                    await self.publisher.push_quote_snapshot(
                        user_id, chat_id, data.get("quotes") or [], confirmed_version=version,
                    )
        except Exception:
            logger.exception("quote state publication failed")
        return ToolExecution(result)

    async def _has_current_quote(self) -> bool:
        context = self.ride_turn_context
        if context.quote_session_id is None or self.location_service is None:
            return False
        try:
            async with self.location_service.session_factory() as session:
                row = await TripLocationRepository(session).get_owned(
                    context.chat_session_id, context.user_id,
                )
                return self._matches_current_quote(row)
        except StateMissing:
            return False

    def _matches_current_quote(self, row: TripLocations) -> bool:
        return (
            row.status == "CONFIRMED"
            and row.version == self.location_version
            and row.quote_session_id == self.ride_turn_context.quote_session_id
        )

    async def _execute_location_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> ToolExecution:
        """Keep location validation and state publication inside its observation."""
        try:
            validate_tool_call(name, arguments, self.ride_turn_context)
        except ValueError as exc:
            return ToolExecution({
                "success": False, "tool": name, "error": str(exc),
                "failure_kind": "invalid_request",
            })
        if self.location_service is None or self.location_version is None:
            return ToolExecution({
                "success": False, "tool": name,
                "error": "pickup and drop-off state is unavailable",
                "failure_kind": "business",
            })
        result, snapshot = await run_location_tool(
            name, arguments, self.ride_turn_context,
            self.location_service, expected_version=self.location_version,
        )
        required_input = None
        if result.get("success") and snapshot is not None:
            previous_version = self.location_version
            self.location_version = snapshot["version"]
            if self.location_version != previous_version:
                self._replacement_options = None
                self.ride_turn_context = replace(
                    self.ride_turn_context, quote_session_id=None,
                )
            if name in {"search_location", "provide_location_detail"}:
                data = result["data"]
                self._replacement_options = (
                    data if data.get("replacement_search_id") and data.get("options") else None
                )
                if data.get("next_step") == "await_replacement_city":
                    self.replacement_search_id_for_question = data["replacement_search_id"]
                    data["question"] = data["next_question"]
                    return ToolExecution(
                        result, awaiting_input=True,
                        input_purpose="location_detail", input_role=data["role"],
                    )
            if name == "select_location_candidate":
                required_input = required_trip_confirmation(snapshot)
                if required_input is not None:
                    result["data"]["next_action"] = required_input.as_next_action()
            try:
                await self.publisher.push_trip_locations(
                    self.ride_turn_context.user_id,
                    self.ride_turn_context.chat_session_id, snapshot,
                )
            except Exception:
                logger.exception("pickup/drop-off event publish failed")
        return ToolExecution(result, required_human_input=required_input)

    async def _observe_location_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> ToolExecution:
        """Trace recognized location calls, including rejected attempts, once."""
        trace_arguments = {
            key: value for key, value in arguments.items()
            if key in LOCATION_TRACE_ARGUMENTS
            and isinstance(value, (str, int, float, bool, type(None)))
        } if isinstance(arguments, dict) else None
        failure: Exception | None = None
        with get_client().start_as_current_observation(
            as_type="tool", name=name,
            input={
                "arguments": trace_arguments,
                "chat_session_id": str(self.ride_turn_context.chat_session_id),
                "expected_version": self.location_version,
            },
        ) as observation:
            try:
                execution = await self._execute_location_tool(name, arguments)
            except Exception as exc:
                # Do not let automatic exception capture export arbitrary
                # exception text, which can contain request URLs/credentials.
                failure = exc
                observation.update(
                    level="ERROR",
                    status_message="Location tool raised an unexpected exception",
                    metadata={"exception_type": type(exc).__name__},
                    output={"success": False, "tool": name,
                            "error": "Location tool raised an unexpected exception"},
                )
            else:
                result = execution.result
                data = result.get("data") or {}
                lookup_failed = data.get("point_status") == "LOOKUP_FAILED"
                rejected = not result.get("success")
                observation.update(
                    output=result,
                    level="WARNING" if rejected or lookup_failed else "DEFAULT",
                    status_message=(
                        "Location lookup did not produce usable candidates" if lookup_failed
                        else "Location tool rejected the operation" if rejected else None
                    ),
                    metadata={
                        "draft_version": data.get("draft_version"),
                        "point_status": data.get("point_status"),
                        "failure_kind": result.get("failure_kind"),
                        "error_code": data.get("error_code"),
                    },
                )
        if failure is not None:
            raise failure
        if name == "search_location" or execution.result.get("data", {}).get("replacement_search_id"):
            return replace(execution, result=compact_search_location_result(execution.result))
        return execution

    async def __call__(
        self, name: str, arguments: dict[str, Any]
    ) -> ToolExecution:
        """Validate, execute, and retry only provably repeatable calls."""
        if name in LOCATION_TOOL_NAMES:
            return await self._observe_location_tool(name, arguments)
        try:
            validated_arguments = validate_tool_call(name, arguments, self.ride_turn_context)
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
            question = validated_arguments["question"].strip()
            options = self._replacement_options
            if (
                options is not None
                and validated_arguments.get("purpose") == "candidate_selection"
                and validated_arguments.get("role") == options["role"]
            ):
                self.replacement_search_id_for_question = options["replacement_search_id"]
                label = "pickup" if options["role"] == "pickup" else "drop-off"
                choices = "\n".join(f"{item['number']}. {item['label']}" for item in options["options"])
                question = (
                    f"Your current {label} is still selected.\n{choices}\n"
                    "Which option would you like to switch to?"
                )
            with get_client().start_as_current_observation(
                as_type="tool",
                name=name,
                input={"chat_session_id": str(self.ride_turn_context.chat_session_id)},
            ) as observation:
                result = {"success": True, "data": {"question": question}}
                observation.update(output=result)
                return ToolExecution(
                    result, awaiting_input=True,
                    input_purpose=validated_arguments.get("purpose"),
                    input_role=validated_arguments.get("role"),
                )
        if name in {"create_quote_session", "fetch_quotes", "select_quote", "cancel_quote_session"}:
            return await self._run_quote_tool(name, arguments)
        if name == "create_booking" and not await self._has_current_quote():
            return ToolExecution({
                "success": False, "tool": name, "failure_kind": "business",
                "error": "The quote is no longer active for the current pickup and drop-off.",
            })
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
                    if name == "create_booking":
                        result = await execute_tool(
                            name, arguments, self.ride_turn_context,
                            quote_is_current=self._has_current_quote,
                        )
                    else:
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
            if name == "create_booking" and result.get("success"):
                booking_id = uuid.UUID(str(result["data"]["id"]))
                if not await self._record_booking(booking_id):
                    result = {
                        "success": False, "tool": name, "failure_kind": "business",
                        "error": "The pickup, drop-off, or active booking changed while this booking was being prepared.",
                    }
            observation.update(
                output=result,
                metadata={
                    "attempts": attempt,
                    "failure_kind": result.get("failure_kind"),
                },
            )
            return ToolExecution(result)
