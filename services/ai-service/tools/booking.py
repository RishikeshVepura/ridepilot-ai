"""Booking tool handlers."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from integrations.http_client import ToolError, booking_client, quote_client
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
from tools.quote import _match_quote


async def create_booking(
    user_id: str,
    chat_session_id: uuid.UUID | str | None,
    provider: str,
    ride_type: str,
    selected_price: float | None = None,
    quote_session_id: uuid.UUID | str | None = None,
    quote_id: uuid.UUID | str | None = None,
    pickup_address: str | None = None,
    pickup_lat: float | None = None,
    pickup_lng: float | None = None,
    dropoff_address: str | None = None,
    dropoff_lat: float | None = None,
    dropoff_lng: float | None = None,
    currency: str | None = None,
    pickup_eta_minutes: int | None = None,
    *,
    quote_is_current: Callable[[], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Create a booking session in the Booking Service (Requirement 5.1).

    This does NOT confirm anything — it creates a booking in its initial state so
    the price can subsequently be re-verified (:func:`verify_booking`) and, only
    after explicit user approval, confirmed (:func:`confirm_booking`).

    The price is NOT trusted from the model. When a quote_session_id is available,
    this resolves the stored quote for the chosen provider/ride_type and uses its
    price, currency, ETA, quote ID, and route coordinates. The model-facing
    registry never accepts a price from the model. Legacy direct callers can
    supply a fallback price only without a linked quote session.

    Args:
        user_id: The owning user.
        chat_session_id: The chat session this booking belongs to.
        provider: The chosen provider (e.g. "Uber").
        ride_type: The chosen ride type (e.g. "UberX").
        selected_price: Fallback price only; normally resolved from the stored quote.
        quote_session_id: Originating quote session, used to resolve the price.
        quote_id: Optional originating quote.
        pickup_address: Optional pickup label.
        pickup_lat: Optional pickup latitude.
        pickup_lng: Optional pickup longitude.
        dropoff_address: Optional dropoff label.
        dropoff_lat: Optional dropoff latitude.
        dropoff_lng: Optional dropoff longitude.
        currency: Optional ISO currency code (defaults to USD upstream).
        pickup_eta_minutes: Optional pickup ETA in minutes.

    Returns:
        A tool-result envelope wrapping the created BookingOut on success.
    """
    # Resolve the price from the stored quote rather than trusting the model.
    # Read the session, match the chosen provider/ride_type, and use the stored
    # price/currency/eta/quote_id. The model never supplies the price.
    if quote_session_id is not None:
        try:
            state = await quote_client.request(
                "create_booking",
                "GET",
                f"/quotes/sessions/{quote_session_id}",
            )
        except ToolError as exc:
            return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)

        session = state.get("session") or {}
        if session.get("status") == "CANCELLED" or (
            quote_is_current is not None and not await quote_is_current()
        ):
            return _err("create_booking", "quote is no longer active", failure_kind="business")
        if session.get("user_id") != user_id:
            return _err(
                "create_booking", "quote session does not belong to this user",
                failure_kind="invalid_request",
            )
        quotes = state.get("quotes") or []
        matched = _match_quote(quotes, provider, ride_type)
        if matched is None:
            return _err(
                "create_booking",
                f"Could not find a quote for {provider} {ride_type} in the current "
                "session. Available options: " + ", ".join(
                    f"{q.get('provider')} {q.get('ride_type')}" for q in quotes
                ),
            )
        # Trust the stored quote for price and related fields.
        selected_price = matched.get("price", selected_price)
        quote_id = matched.get("id", quote_id)
        currency = matched.get("currency", currency)
        pickup_eta_minutes = matched.get("pickup_eta_minutes", pickup_eta_minutes)
        # Use the exact stored provider/ride_type so the booking matches the quote.
        provider = matched.get("provider", provider)
        ride_type = matched.get("ride_type", ride_type)
        pickup_address = session.get("pickup_address")
        pickup_lat = session.get("pickup_lat")
        pickup_lng = session.get("pickup_lng")
        dropoff_address = session.get("dropoff_address")
        dropoff_lat = session.get("dropoff_lat")
        dropoff_lng = session.get("dropoff_lng")
        coordinates = (pickup_lat, pickup_lng, dropoff_lat, dropoff_lng)
        if any(value is None for value in coordinates):
            return _err(
                "create_booking", "quote session has incomplete ride coordinates",
                failure_kind="invalid_request",
            )

    if selected_price is None:
        return _err(
            "create_booking",
            "No price available for the selected ride — fetch and select a quote "
            "before creating a booking.",
        )

    # Legacy direct callers without a linked quote session use stand-in
    # coordinates. Model-facing execution always supplies a quote session.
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
                "provider": provider,
                "ride_type": ride_type,
                "selected_price": selected_price,
                "quote_session_id": quote_session_id,
                "quote_id": quote_id,
                "pickup_address": pickup_address,
                "pickup_lat": pickup_lat,
                "pickup_lng": pickup_lng,
                "dropoff_address": dropoff_address,
                "dropoff_lat": dropoff_lat,
                "dropoff_lng": dropoff_lng,
                "currency": currency,
                "pickup_eta_minutes": pickup_eta_minutes,
            }
        )
    )
    try:
        data = await booking_client.request(
            "create_booking",
            "POST",
            "/bookings",
            json_body=body,
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


async def verify_booking(booking_id: uuid.UUID | str) -> dict[str, Any]:
    """Re-verify a booking's final price with the provider (Requirements 5.2, 5.3).

    Returns the selected vs final price and whether they differ so the assistant
    can decide whether explicit re-confirmation is required before confirming.

    Args:
        booking_id: The booking to re-verify.

    Returns:
        A tool-result envelope wrapping the VerifyBookingResponse on success.
    """
    try:
        data = await booking_client.request(
            "verify_booking",
            "POST",
            f"/bookings/{booking_id}/verify",
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


async def get_booking(booking_id: uuid.UUID | str) -> dict[str, Any]:
    """Read authoritative booking state and verification version for approval."""
    try:
        data = await booking_client.request(
            "get_booking", "GET", f"/bookings/{booking_id}"
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


async def confirm_booking(
    booking_id: uuid.UUID | str, confirmed: bool,
    approved_price_ceiling: float | None = None,
    verification_version: uuid.UUID | str | None = None,
) -> dict[str, Any]:
    """Confirm a booking — ONLY with explicit user approval (Requirements 5.4, 5.6).

    The model-facing executor requires a trusted approval grant and injects its
    approved price ceiling. Booking Service independently enforces that ceiling.

    Args:
        booking_id: The booking to confirm.
        confirmed: Must be ``True`` (explicit user approval). Any other value is
            forwarded and rejected upstream.
        approved_price_ceiling: Maximum price from the approved offer.
        verification_version: Exact verification record approved by the user.

    Returns:
        A tool-result envelope wrapping the ConfirmBookingResponse on success, or
        the upstream rejection on failure.
    """
    body = {"confirmed": bool(confirmed)}
    if approved_price_ceiling is not None:
        body["approved_price_ceiling"] = approved_price_ceiling
    if verification_version is not None:
        body["verification_version"] = str(verification_version)
    try:
        data = await booking_client.request(
            "confirm_booking",
            "POST",
            f"/bookings/{booking_id}/confirm",
            json_body=body,
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


async def cancel_booking(booking_id: uuid.UUID | str) -> dict[str, Any]:
    """Cancel a booking with the provider (Requirement 6.4).

    Args:
        booking_id: The booking to cancel.

    Returns:
        A tool-result envelope wrapping the updated BookingOut on success.
    """
    try:
        data = await booking_client.request(
            "cancel_booking",
            "POST",
            f"/bookings/{booking_id}/cancel",
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


async def get_booking_events(booking_id: uuid.UUID | str) -> dict[str, Any]:
    """Fetch the ride timeline (booking events) for a booking (Requirement 6.2).

    Args:
        booking_id: The booking whose events to fetch.

    Returns:
        A tool-result envelope wrapping the BookingEventsResponse on success.
    """
    try:
        data = await booking_client.request(
            "get_booking_events",
            "GET",
            f"/bookings/{booking_id}/events",
        )
    except ToolError as exc:
        return _err(exc.tool, exc.message, exc.status_code, exc.failure_kind)
    return _ok(data)


