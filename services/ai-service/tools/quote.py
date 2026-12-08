"""Quote tool handlers."""

from __future__ import annotations

import uuid
from typing import Any

from integrations.http_client import ToolError, quote_client
from tools.context import (
    TEST_DROPOFF_LAT,
    TEST_DROPOFF_LNG,
    TEST_PICKUP_LAT,
    TEST_PICKUP_LNG,
    _drop_none,
    _err,
    _ok,
    _stringify_ids,
)


async def create_quote_session(
    user_id: str,
    chat_session_id: uuid.UUID | str | None = None,
    pickup_address: str | None = None,
    pickup_lat: float | None = None,
    pickup_lng: float | None = None,
    dropoff_address: str | None = None,
    dropoff_lat: float | None = None,
    dropoff_lng: float | None = None,
) -> dict[str, Any]:
    """Create a quote session in the Quote Service (Requirement 1.4).

    Pickup/dropoff are optional at creation; coordinates are required upstream
    before quotes can be fetched, so a session may be created with addresses only
    and refined later.

    Args:
        user_id: The owning user.
        chat_session_id: The chat session this search belongs to.
        pickup_address: Optional free-form pickup label.
        pickup_lat: Optional pickup latitude.
        pickup_lng: Optional pickup longitude.
        dropoff_address: Optional free-form dropoff label.
        dropoff_lat: Optional dropoff latitude.
        dropoff_lng: Optional dropoff longitude.

    Returns:
        A tool-result envelope wrapping the created QuoteSessionOut on success.
    """
    # Backfill any missing coordinates with the fixed test coordinates. A real
    # GPS pickup (when the frontend sends it) still takes precedence; this only
    # fills what is unknown so the model never needs to supply — or fabricate —
    # lat/lng. Remove once real geocoding is in place.
    if pickup_lat is None or pickup_lng is None:
        pickup_lat = TEST_PICKUP_LAT
        pickup_lng = TEST_PICKUP_LNG
    if dropoff_lat is None or dropoff_lng is None:
        dropoff_lat = TEST_DROPOFF_LAT
        dropoff_lng = TEST_DROPOFF_LNG

    body = _stringify_ids(
        _drop_none(
            {
                "user_id": user_id,
                "chat_session_id": chat_session_id,
                "pickup_address": pickup_address,
                "pickup_lat": pickup_lat,
                "pickup_lng": pickup_lng,
                "dropoff_address": dropoff_address,
                "dropoff_lat": dropoff_lat,
                "dropoff_lng": dropoff_lng,
            }
        )
    )
    try:
        data = await quote_client.request(
            "create_quote_session",
            "POST",
            "/quotes/sessions",
            json_body=body,
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


async def get_quote_session(quote_session_id: uuid.UUID | str) -> dict[str, Any]:
    """Read a quote session's current state and stored quotes (read-only).

    Internal helper (not exposed to the LLM as a tool): used to build the
    authoritative ride-state summary injected into each turn so the model can see
    what is already known — pickup/dropoff, search status, and whether quotes
    have been fetched — instead of re-asking. Never mutates state.

    Args:
        quote_session_id: The quote session to read.

    Returns:
        A tool-result envelope wrapping the SessionStateResponse on success.
    """
    try:
        data = await quote_client.request(
            "get_quote_session",
            "GET",
            f"/quotes/sessions/{quote_session_id}",
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


async def fetch_quotes(quote_session_id: uuid.UUID | str) -> dict[str, Any]:
    """Fetch quotes from all providers for a quote session (Requirements 2.1, 2.2).

    The Quote Service fans out to every provider in parallel and normalizes the
    results; this tool simply returns that structured payload (quotes plus any
    unavailable providers) for the assistant to summarize (Requirement 2.4).

    Args:
        quote_session_id: The quote session to fetch quotes for.

    Returns:
        A tool-result envelope wrapping the FetchQuotesResponse on success.
    """
    try:
        data = await quote_client.request(
            "fetch_quotes",
            "POST",
            f"/quotes/sessions/{quote_session_id}/fetch",
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


def _match_quote(
    quotes: list[dict[str, Any]], provider: str, ride_type: str
) -> dict[str, Any] | None:
    """Find the exact stored provider and ride type chosen by the user.

    A fuzzy match could silently select a different ride, so mismatch is explicit.

    Args:
        quotes: The session's current quotes (each a dict with provider/ride_type).
        provider: The chosen provider key (e.g. "uber").
        ride_type: The chosen ride type label (e.g. "UberX").

    Returns:
        The matched quote dict, or None when nothing matches.
    """
    provider_lower = provider.lower().strip()
    ride_type_lower = ride_type.lower().strip()
    matched = next(
        (
            q for q in quotes
            if q.get("provider", "").lower() == provider_lower
            and q.get("ride_type", "").lower() == ride_type_lower
        ),
        None,
    )
    return matched


async def select_quote(
    quote_session_id: uuid.UUID | str,
    provider: str,
    ride_type: str,
) -> dict[str, Any]:
    """Record the user's chosen quote by provider and ride type (Requirement 4.1).

    The model tells us which option the user picked (e.g. provider="uber",
    ride_type="UberX"). This function resolves the actual quote_id by reading
    the session's current quotes, then calls the Quote Service /select endpoint.
    The model never needs to know or supply a quote_id.

    Args:
        quote_session_id: The quote session the selection belongs to.
        provider: The chosen provider key (e.g. "uber", "lyft", "waymo").
        ride_type: The chosen ride type label (e.g. "UberX", "Lyft Standard").

    Returns:
        A tool-result envelope wrapping the SelectQuoteResponse on success, or
        an error envelope when the provider/ride_type combination is not found.
    """
    # Fetch the current quotes for this session so we can resolve the quote_id.
    try:
        state = await quote_client.request(
            "select_quote",
            "GET",
            f"/quotes/sessions/{quote_session_id}",
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)

    quotes = state.get("quotes") or []
    matched = _match_quote(quotes, provider, ride_type)
    if matched is None:
        return _err(
            "select_quote",
            f"Could not find a quote for {provider} {ride_type} "
            "in the current session. "
            "Available options: " + ", ".join(
                f"{q.get('provider')} {q.get('ride_type')}" for q in quotes
            ),
        )

    quote_id = matched["id"]
    body = _stringify_ids({"quote_id": quote_id})
    try:
        data = await quote_client.request(
            "select_quote",
            "POST",
            f"/quotes/sessions/{quote_session_id}/select",
            json_body=body,
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


async def cancel_quote_session(quote_session_id: uuid.UUID | str) -> dict[str, Any]:
    """Cancel an active quote session.

    Args:
        quote_session_id: The quote session to cancel.

    Returns:
        A tool-result envelope wrapping the updated QuoteSessionOut on success.
    """
    try:
        data = await quote_client.request(
            "cancel_quote_session",
            "POST",
            f"/quotes/sessions/{quote_session_id}/cancel",
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


