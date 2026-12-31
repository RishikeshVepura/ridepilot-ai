"""Apply one versioned browser location action in a short transaction."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.chat_models import ChatSession
from models.trip_location_models import TripLocationAction
from repositories.agent_steer_repository import AgentSteerRepository
from repositories.trip_location_repository import (
    InvalidTransition,
    StaleVersion,
    TripLocationRepository,
)
from schemas.trip_location_schemas import (
    ChangePoint,
    ConfirmPoints,
    GPSFailed,
    PinAction,
    SelectCandidate,
    SelectReplacementCandidate,
    SubmitGPS,
    TripLocationActionRequest,
)
from services.location_service import location_snapshot


@dataclass(frozen=True)
class AppliedLocationAction:
    snapshot: dict[str, Any]
    action: dict[str, Any]
    created: bool
    steer_event_id: int | None = None


def action_status(row: TripLocationAction) -> dict[str, Any]:
    return {
        "action_id": str(row.action_id),
        "type": row.action_type,
        "expected_version": row.expected_version,
        "result_version": row.result_version,
        "turn_id": str(row.turn_id) if row.turn_id else None,
        "continuation_status": row.continuation_status,
        "continuation_message_id": (
            str(row.continuation_message_id) if row.continuation_message_id else None
        ),
        "continuation_retry_safe": row.continuation_retry_safe,
        "request_payload": row.request_payload,
    }


class TripLocationActionService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory
        self.steers = AgentSteerRepository(session_factory)

    async def create_session(self, user_id: str) -> uuid.UUID:
        chat_session_id = uuid.uuid4()
        async with self.session_factory() as session, session.begin():
            session.add(ChatSession(id=chat_session_id, user_id=user_id))
            await session.flush()
            await TripLocationRepository(session).create_for_session(
                chat_session_id, user_id,
            )
        return chat_session_id

    async def apply(
        self, chat_session_id: uuid.UUID, request: TripLocationActionRequest,
    ) -> AppliedLocationAction:
        action_body = request.action
        payload = action_body.model_dump(mode="json")
        steer_event_id: int | None = None
        async with self.session_factory() as session, session.begin():
            repo = TripLocationRepository(session)
            row = await repo.create_for_session(chat_session_id, request.user_id)
            saved, created = await repo.get_or_create_action(
                chat_session_id, request.action_id, action_body.type,
                payload, request.expected_version,
            )
            if not created:
                return AppliedLocationAction(
                    location_snapshot(row), action_status(saved), False,
                )
            repo.require_version(row, request.expected_version)
            if isinstance(action_body, (SelectCandidate, SelectReplacementCandidate)):
                if isinstance(action_body, SelectReplacementCandidate):
                    stale_nearby = await repo.choose_replacement_candidate(
                        row, action_body.role, action_body.search_id, action_body.candidate_id,
                        expected_version=request.expected_version,
                    )
                else:
                    stale_nearby = await repo.select_candidate(
                        row, action_body.role, action_body.candidate_id,
                        expected_version=request.expected_version,
                    )
                if stale_nearby:
                    steer_event_id = await self.steers.enqueue(
                        session, chat_session_id=chat_session_id,
                        event_type="location_nearby_search_stale",
                        source_key=f"location-action:{request.action_id}:nearby-stale",
                        coalesce_key="nearby-dropoff-search",
                        payload={"action_id": str(request.action_id),
                                 "version": row.version},
                    )
                saved.continuation_status = "PENDING"
                saved.turn_id = uuid.uuid4()
            elif isinstance(action_body, SubmitGPS):
                stale_nearby = await repo.set_point(
                    row, "pickup", action_body.lat, action_body.lng,
                    source="gps", expected_version=request.expected_version,
                    gps_accuracy_m=action_body.accuracy_m,
                    gps_captured_at=action_body.captured_at,
                )
                if stale_nearby:
                    steer_event_id = await self.steers.enqueue(
                        session, chat_session_id=chat_session_id,
                        event_type="location_nearby_search_stale",
                        source_key=f"location-action:{request.action_id}:nearby-stale",
                        coalesce_key="nearby-dropoff-search",
                        payload={"action_id": str(request.action_id),
                                 "version": row.version},
                    )
                    saved.continuation_status = "PENDING"
                    saved.turn_id = uuid.uuid4()
            elif isinstance(action_body, PinAction):
                if (action_body.type == "move_pin"
                        and getattr(row, f"{action_body.role}_status") != "SELECTED"):
                    raise InvalidTransition("only a selected point can be moved")
                stale_nearby = await repo.set_point(
                    row, action_body.role, action_body.lat, action_body.lng,
                    source="manual_pin", expected_version=request.expected_version,
                )
                if stale_nearby:
                    steer_event_id = await self.steers.enqueue(
                        session, chat_session_id=chat_session_id,
                        event_type="location_nearby_search_stale",
                        source_key=f"location-action:{request.action_id}:nearby-stale",
                        coalesce_key="nearby-dropoff-search",
                        payload={"action_id": str(request.action_id),
                                 "version": row.version},
                    )
                    saved.continuation_status = "PENDING"
                    saved.turn_id = uuid.uuid4()
            elif isinstance(action_body, ChangePoint):
                await repo.clear_point(
                    row, action_body.role, expected_version=request.expected_version,
                )
            elif isinstance(action_body, GPSFailed):
                row.pickup_error_code = f"GPS_{action_body.reason}"
                if row.pickup_status != "SELECTED":
                    row.pickup_status = "LOOKUP_FAILED"
                row.version += 1
                # Keep the confirmation identity and quote key stable because
                # a failed browser fix leaves both points intact.
                if row.status != "CONFIRMED":
                    repo._update_status(row)
            elif isinstance(action_body, ConfirmPoints):
                repo.confirm_points(row, expected_version=request.expected_version)
                if row.version != request.expected_version:
                    saved.continuation_status = "PENDING"
                    saved.turn_id = uuid.uuid4()
            else:
                raise InvalidTransition("unsupported location action")
            saved.result_version = row.version
            await session.flush()
            return AppliedLocationAction(
                location_snapshot(row), action_status(saved), True, steer_event_id,
            )

    async def get_action(
        self, chat_session_id: uuid.UUID, user_id: str, action_id: uuid.UUID,
    ) -> dict[str, Any]:
        async with self.session_factory() as session:
            await TripLocationRepository(session).get_owned(chat_session_id, user_id)
            saved = await session.get(TripLocationAction, (chat_session_id, action_id))
            if saved is None:
                raise LookupError("location action not found")
            return action_status(saved)

    async def claim_continuation(
        self, chat_session_id: uuid.UUID, user_id: str, action_id: uuid.UUID,
        *, resume: bool = False,
    ) -> dict[str, Any] | None:
        async with self.session_factory() as session, session.begin():
            repo = TripLocationRepository(session)
            row = await repo.get_owned(chat_session_id, user_id, for_update=True)
            saved = await session.get(
                TripLocationAction, (chat_session_id, action_id), with_for_update=True,
            )
            if saved is None:
                raise LookupError("location action not found")
            if resume:
                if saved.continuation_status != "FAILED" or not saved.continuation_retry_safe:
                    raise InvalidTransition("this agent continuation cannot be retried")
                if row.version != saved.result_version:
                    raise StaleVersion(row.version)
                saved.turn_id = uuid.uuid4()
                saved.continuation_message_id = None
            elif saved.continuation_status != "PENDING":
                return None
            if (row.version != saved.result_version
                    and saved.action_type not in {"move_pin", "place_pin", "submit_gps"}):
                raise StaleVersion(row.version)
            saved.continuation_status = "RUNNING"
            return action_status(saved)

    async def mark_steer_delivered(
        self, chat_session_id: uuid.UUID, action_id: uuid.UUID,
    ) -> None:
        async with self.session_factory() as session, session.begin():
            saved = await session.get(
                TripLocationAction, (chat_session_id, action_id), with_for_update=True,
            )
            if saved is not None and saved.continuation_status == "PENDING":
                saved.continuation_status = "COMPLETED"

    async def fail_pending_continuation(
        self, chat_session_id: uuid.UUID, action_id: uuid.UUID,
    ) -> None:
        async with self.session_factory() as session, session.begin():
            saved = await session.get(
                TripLocationAction, (chat_session_id, action_id), with_for_update=True,
            )
            if saved is not None and saved.continuation_status == "PENDING":
                saved.continuation_status = "FAILED"
                saved.continuation_retry_safe = True

    async def finish_continuation(
        self, chat_session_id: uuid.UUID, action_id: uuid.UUID,
        turn_id: uuid.UUID, *, success: bool,
        message_id: uuid.UUID | None, retry_safe: bool,
    ) -> None:
        async with self.session_factory() as session, session.begin():
            saved = await session.get(
                TripLocationAction, (chat_session_id, action_id), with_for_update=True,
            )
            if saved is None or saved.turn_id != turn_id or saved.continuation_status != "RUNNING":
                return
            saved.continuation_status = "COMPLETED" if success else "FAILED"
            saved.continuation_message_id = message_id
            saved.continuation_retry_safe = retry_safe
