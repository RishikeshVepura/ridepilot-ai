"""Expose chat replies and server-pushed updates as separate SSE endpoints.

POST /api/chat/message delegates turn preparation and persistence to ChatService.
GET /api/stream subscribes to booking and ride events.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_chat_service, get_session
from infra.event_bus import SessionKey, event_bus, make_session_key
from repositories.chat_repository import ChatSessionOwnershipError
from schemas.chat_schemas import ChatMessageRequest
from services.chat_service import ChatService

router = APIRouter(tags=["chat"])

# How often (seconds) to emit an SSE keepalive comment on an idle stream.
SSE_KEEPALIVE_INTERVAL_SECONDS = 15.0

# Standard SSE response headers. Disable caching and proxy buffering so events
# are delivered immediately, and keep the connection alive for the stream's life.
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def format_sse(event: dict) -> str:
    """Serialize an event dict as a single SSE ``data:`` frame.

    Produces ``data: <json>\\n\\n`` — the JSON payload on one data line followed
    by the blank line that terminates the event.
    """
    return f"data: {json.dumps(event)}\n\n"


def _keepalive_comment() -> str:
    """Return an SSE comment frame used to keep an idle connection open."""
    return ": keepalive\n\n"


@router.post("/api/chat/message")
async def post_chat_message(
    req: ChatMessageRequest,
    db: AsyncSession = Depends(get_session),
    chat_service: ChatService = Depends(get_chat_service),
) -> StreamingResponse:
    """Prepare a turn, then frame its reply as SSE events for the frontend."""
    # Prepare before returning StreamingResponse so invalid session access is
    # an HTTP error instead of a failure after SSE headers have been sent.
    try:
        turn = await chat_service.prepare_turn(req, db)
    except ChatSessionOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    async def event_stream() -> AsyncIterator[str]:
        """Serialize the prepared turn's reply without owning turn state."""
        if turn.is_new_session:
            yield format_sse(
                {
                    "type": "session_created",
                    "chat_session_id": str(turn.chat_session_id),
                }
            )

        async for item in chat_service.stream_reply(turn):
            if isinstance(item, dict):
                yield format_sse(item)
            else:
                yield format_sse({"type": "token", "content": item})

        yield format_sse({"type": "done"})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.get("/api/stream/{user_id}/{chat_session_id}")
async def stream_session_events(
    user_id: str, chat_session_id: uuid.UUID, request: Request
) -> StreamingResponse:
    """Open the SSE stream of server-pushed events for one chat session.

    Subscribes to the per-session event bus and relays server-initiated events
    (``booking_update`` / ``ride_status`` updates). The assistant's reply to a
    message is NOT carried here; it streams on the POST response. Each session has
    its own independent stream (Requirement 7.2). The subscription is always
    removed on disconnect so the event bus does not leak queues.
    """
    key: SessionKey = make_session_key(user_id, chat_session_id)

    async def event_stream() -> AsyncIterator[str]:
        """Relay published events to the client until it disconnects."""
        queue = await event_bus.subscribe(key)
        try:
            while True:
                # Stop promptly if the client has gone away.
                if await request.is_disconnected():
                    break
                try:
                    # Wake periodically even with no events so we can send a
                    # keepalive and re-check for disconnect.
                    event = await asyncio.wait_for(
                        queue.get(), timeout=SSE_KEEPALIVE_INTERVAL_SECONDS
                    )
                except asyncio.TimeoutError:
                    yield _keepalive_comment()
                    continue
                yield format_sse(event)
        finally:
            # Always clean up the subscription, whatever ended the stream.
            await event_bus.unsubscribe(key, queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )
