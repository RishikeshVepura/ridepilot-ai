"""Versioned browser actions and reads for pickup and drop-off."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, Response, StreamingResponse

from api.chat_routes import SSE_HEADERS, format_sse
from api.dependencies import get_chat_service
from repositories.trip_location_repository import (
    ActionConflict, InvalidTransition, SessionMissing, SessionNotOwned,
    StaleReplacement, StaleVersion,
)
from schemas.trip_location_schemas import (
    CreateChatSessionRequest, TripLocationActionRequest,
)
from services.chat_service import ChatService

router = APIRouter(prefix="/api/trip-locations", tags=["trip-locations"])
PRIVATE_HEADERS = {"Cache-Control": "no-store"}


async def _current_conflict(
    service: ChatService, chat_session_id: uuid.UUID, user_id: str,
    code: str,
) -> HTTPException:
    snapshot = await service.location_service.get_snapshot(chat_session_id, user_id)
    return HTTPException(status_code=409, detail={"code": code, "draft": snapshot})


def _action_response(snapshot: dict, action: dict) -> dict:
    return {"trip_locations": snapshot, "action": action}


def _stream_action(snapshot: dict, queue) -> StreamingResponse:
    async def events() -> AsyncIterator[str]:
        yield format_sse({"type": "trip_locations", "trip_locations": snapshot})
        while True:
            event = await queue.get()
            yield format_sse(event)
            if event.get("type") == "done":
                return

    return StreamingResponse(
        events(), media_type="text/event-stream", headers=SSE_HEADERS,
    )


@router.get("/{chat_session_id}")
async def get_trip_locations(
    chat_session_id: uuid.UUID, user_id: str,
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    try:
        snapshot = await service.location_service.get_snapshot(chat_session_id, user_id)
    except SessionNotOwned as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SessionMissing as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse(snapshot, headers=PRIVATE_HEADERS)


@router.post("/{chat_session_id}/actions")
async def post_trip_location_action(
    chat_session_id: uuid.UUID, request: TripLocationActionRequest,
    service: ChatService = Depends(get_chat_service),
) -> Response:
    try:
        applied = await service.action_service.apply(chat_session_id, request)
    except SessionNotOwned as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SessionMissing as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StaleVersion as exc:
        raise await _current_conflict(
            service, chat_session_id, request.user_id, "STALE_DRAFT",
        ) from exc
    except StaleReplacement as exc:
        raise await _current_conflict(
            service, chat_session_id, request.user_id, "STALE_REPLACEMENT",
        ) from exc
    except ActionConflict as exc:
        raise await _current_conflict(
            service, chat_session_id, request.user_id, "ACTION_ID_CONFLICT",
        ) from exc
    except (InvalidTransition, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if applied.created:
        await service.publisher.push_trip_locations(
            request.user_id, chat_session_id, applied.snapshot,
        )
        if (applied.steer_event_id is not None
                and applied.action["type"] not in {"select_candidate", "select_replacement_candidate"}):
            await service.deliver_location_steer(
                chat_session_id, request.user_id, request.action_id,
                applied.steer_event_id,
            )
            return JSONResponse(_action_response(applied.snapshot, applied.action),
                                headers=PRIVATE_HEADERS)
        if applied.action["continuation_status"] == "PENDING":
            try:
                queue = await service.start_location_action_turn(
                    chat_session_id, request.user_id, request.action_id,
                )
            except StaleVersion as exc:
                raise await _current_conflict(
                    service, chat_session_id, request.user_id, "STALE_DRAFT",
                ) from exc
            if queue is not None:
                return _stream_action(applied.snapshot, queue)
    status = 202 if applied.action["continuation_status"] in {"PENDING", "RUNNING"} else 200
    return JSONResponse(_action_response(applied.snapshot, applied.action),
                        status_code=status, headers=PRIVATE_HEADERS)


@router.get("/{chat_session_id}/actions/{action_id}")
async def get_trip_location_action(
    chat_session_id: uuid.UUID, action_id: uuid.UUID, user_id: str,
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    try:
        action = await service.action_service.get_action(
            chat_session_id, user_id, action_id,
        )
        snapshot = await service.location_service.get_snapshot(chat_session_id, user_id)
    except SessionNotOwned as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SessionMissing as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse(_action_response(snapshot, action), headers=PRIVATE_HEADERS)


@router.post("/{chat_session_id}/actions/{action_id}/resume")
async def resume_trip_location_action(
    chat_session_id: uuid.UUID, action_id: uuid.UUID,
    request: CreateChatSessionRequest,
    service: ChatService = Depends(get_chat_service),
) -> StreamingResponse:
    try:
        snapshot = await service.location_service.get_snapshot(
            chat_session_id, request.user_id,
        )
        queue = await service.start_location_action_turn(
            chat_session_id, request.user_id, action_id, resume=True,
        )
    except SessionNotOwned as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SessionMissing as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StaleVersion as exc:
        raise await _current_conflict(
            service, chat_session_id, request.user_id, "STALE_DRAFT",
        ) from exc
    except InvalidTransition as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if queue is None:
        raise HTTPException(status_code=409, detail="continuation is already running")
    return _stream_action(snapshot, queue)
