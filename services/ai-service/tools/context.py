"""Ride turn context and tool result helpers."""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RideTurnContext:
    """Chat identity and ride state for one message's agent turn.

    Built in ChatService from the validated request and stored chat links, then
    passed to tool execution. IDs never come from model output. ``user_id`` is
    client-supplied in this MVP, so this context does not authenticate a user.
    Optional location is the GPS pickup sent with this turn.

    The quote/booking ids reflect the chat session's currently linked ride state
    so the agent can resume mid-flow across turns; they are advisory hints,
    with the Quote/Booking services remaining the source of truth (Requirement
    9.5).
    """

    user_id: str
    chat_session_id: uuid.UUID
    quote_session_id: uuid.UUID | None = None
    booking_id: uuid.UUID | None = None
    pickup_lat: float | None = None
    pickup_lng: float | None = None
    location_version: int | None = None
    user_message_id: uuid.UUID | None = None
    user_message: str | None = None


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    """Wrap a successful upstream payload in the standard tool-result envelope.

    Args:
        data: The upstream response body (already JSON-decoded).

    Returns:
        ``{"success": True, "data": data}``.
    """
    return {"success": True, "data": data}


def _err(
    tool: str, message: str, status_code: int | None = None,
    failure_kind: str = "backend_rejected",
) -> dict[str, Any]:
    """Build the standard error envelope for a failed tool call.

    Args:
        tool: The tool that failed (for logging/telemetry and LLM context).
        message: A clean, assistant-safe description of what went wrong.
        status_code: The upstream HTTP status, when the failure was an HTTP error.
        failure_kind: Retry classification for the agent loop.

    Returns:
        A failed tool result with status and failure classification.
    """
    return {
        "success": False,
        "tool": tool,
        "error": message,
        "status_code": status_code,
        "failure_kind": failure_kind,
    }


def _drop_none(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``payload`` without keys whose value is ``None``.

    Optional pickup/dropoff fields are passed through as keyword arguments; this
    keeps them out of the JSON body when unset so upstream defaults apply rather
    than sending explicit nulls.

    Args:
        payload: The candidate request body.

    Returns:
        A new dict containing only the keys with non-None values.
    """
    return {key: value for key, value in payload.items() if value is not None}


def _stringify_ids(payload: dict[str, Any]) -> dict[str, Any]:
    """Coerce any UUID values in a payload to strings for JSON serialization.

    Args:
        payload: A request body that may contain ``uuid.UUID`` values.

    Returns:
        A new dict with UUIDs replaced by their string form; other values are
        passed through unchanged.
    """
    return {
        key: (str(value) if isinstance(value, uuid.UUID) else value)
        for key, value in payload.items()
    }


# Fixed test coordinates. The system has no address geocoding yet, so it does not
# know the real lat/lng for a pickup or dropoff — and the LLM must NOT invent them
# (it has no way to know real coordinates and would fabricate values). Until a
# proper geocoding step exists, these stand-in coordinates (downtown Phoenix →
# Sky Harbor airport by default) are injected whenever a coordinate is missing, so
# the Quote/Booking services — which require all four — can still operate. The
# mock providers ignore coordinates for pricing, so the values only need to be
# valid. Override via env to test a different locale.
TEST_PICKUP_LAT = float(os.getenv("TEST_PICKUP_LAT", "33.42478425099026"))
TEST_PICKUP_LNG = float(os.getenv("TEST_PICKUP_LNG", "-111.94232584659265"))
TEST_DROPOFF_LAT = float(os.getenv("TEST_DROPOFF_LAT", "33.43561388126599"))
TEST_DROPOFF_LNG = float(os.getenv("TEST_DROPOFF_LNG", "-112.010214086741"))

