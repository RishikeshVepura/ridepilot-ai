"""Read linked ride state and describe it for the current model turn."""

from __future__ import annotations

import math

from tools.context import RideTurnContext
from tools.quote import get_quote_session


async def build_ride_state_block(
    ride_turn_context: RideTurnContext,
    location_snapshot: dict | None = None,
) -> str:
    """Summarize authoritative quote and booking state for the model.

    A failed quote lookup stays a best-effort context failure. It must not claim
    that a linked search disappeared or fail the entire chat turn.
    """
    header = (
        "[Current ride state — provided by the backend and authoritative. Trust "
        "this over assumptions, and do not ask again for anything already listed.]"
    )
    lines = [header]
    if location_snapshot is not None:
        lines.append(
            f"- Pickup/drop-off draft version: {location_snapshot['version']}; "
            f"status: {location_snapshot['status']}."
        )
        if location_snapshot["status"] == "CONFIRMED":
            lines.append("- The rider confirmed both points. Use their saved locations for quotes.")
        for role, label in (("pickup", "Pickup"), ("dropoff", "Drop-off")):
            point = location_snapshot[role]
            selected = point.get("label") if point["status"] == "SELECTED" else None
            lines.append(f"- {label}: {point['status']}" + (f" — {selected}" if selected else "."))
            if point["status"] == "NEEDS_DETAIL":
                lines.append(
                    f"  Saved query: {point.get('query')}; needed: {point.get('needed_detail')}."
                )
                if role == "dropoff" and point.get("needed_detail") == "pickup_required":
                    pickup = location_snapshot["pickup"]
                    lat, lng = pickup.get("lat"), pickup.get("lng")
                    pickup_ready = (
                        pickup["status"] == "SELECTED"
                        and lat is not None and lng is not None
                        and math.isfinite(lat) and math.isfinite(lng)
                        and -90 <= lat <= 90 and -180 <= lng <= 180
                    )
                    if pickup_ready:
                        lines.append(
                            "  Pickup is already resolved. The destination intent "
                            "remains saved for search; do not ask for pickup again."
                        )
                    else:
                        lines.append(
                            "  Destination intent is saved. Resolve pickup first: offer "
                            "current location or ask for a pickup address. Do not ask "
                            "for the destination again or search it before pickup is selected."
                        )
            if point["status"] == "NEEDS_REFRESH":
                lines.append(
                    f"  Saved query: {point.get('query')}. Previous nearby choices "
                    "are stale after the pickup changed; search again using "
                    "the current pickup or ask for an area."
                )
            if (
                point["status"] == "AWAITING_SELECTION"
                and point.get("last_presented_generation") == point.get("search_generation")
                and point.get("last_presented_message_id") is not None
            ):
                for candidate in point.get("candidates", []):
                    lines.append(
                        f"  Option {candidate['ordinal']}: {candidate['label']}"
                    )
        if location_snapshot.get("pending_confirmation_version") == location_snapshot["version"]:
            lines.append("- A pickup-and-drop-off confirmation question is pending for this version.")

    if (
        ride_turn_context.quote_session_id is None
        and ride_turn_context.booking_id is None
    ):
        gps = "available" if ride_turn_context.pickup_lat is not None else "not shared"
        lines.append("- No active ride search and no booking yet.")
        lines.append(f"- User GPS pickup this turn: {gps}.")
        return "\n".join(lines)

    if ride_turn_context.quote_session_id is not None:
        try:
            detail = await get_quote_session(ride_turn_context.quote_session_id)
        except Exception:  # noqa: BLE001 - context lookup is best effort
            detail = {"success": False}

        if detail.get("success"):
            data = detail.get("data") or {}
            session = data.get("session") or {}
            quotes = data.get("quotes") or []
            pickup = session.get("pickup_address") or "(set)"
            dropoff = session.get("dropoff_address") or "(set)"
            status = session.get("status") or "unknown"
            fetched = "yes" if quotes else "no"
            lines.append(
                f"- Active ride search: yes (id {ride_turn_context.quote_session_id})."
            )
            lines.append(f"- Pickup: {pickup}")
            lines.append(f"- Dropoff: {dropoff}")
            lines.append(f"- Search status: {status}")
            lines.append(f"- Quotes fetched: {fetched}")
            lines.append(
                "- You already have the pickup and dropoff above; do NOT ask the "
                "user for their location."
            )
            # Selection needs exact provider and ride-type values from stored
            # quotes; small models may otherwise paraphrase them.
            if quotes:
                lines.append(
                    "- Available options (copy these exact provider and ride_type "
                    "values when selecting an option):"
                )
                for quote in quotes:
                    if not quote.get("available", True):
                        continue
                    provider = quote.get("provider", "")
                    ride_type = quote.get("ride_type", "")
                    price = quote.get("price")
                    eta = quote.get("pickup_eta_minutes")
                    price_str = (
                        f"${price:.2f}" if isinstance(price, (int, float)) else "n/a"
                    )
                    eta_str = f"{eta} min" if eta is not None else "n/a"
                    lines.append(
                        f'    • provider="{provider}", ride_type="{ride_type}" '
                        f"({price_str}, pickup {eta_str})"
                    )
            if status == "QUOTE_SELECTED" and ride_turn_context.booking_id is None:
                lines.append(
                    "- A quote is SELECTED but no booking exists yet. The ride "
                    "has not been booked."
                )
        else:
            lines.append(
                f"- Active ride search: yes (id {ride_turn_context.quote_session_id}); live "
                "details are momentarily unavailable, but a pickup and dropoff "
                "are already set — do not re-ask for the location."
            )

    lines.append(
        f"- Active booking: yes (id {ride_turn_context.booking_id}). Check the recorded "
        "approval and confirmation state before claiming the ride is booked."
        if ride_turn_context.booking_id is not None
        else "- Booking: none yet."
    )
    return "\n".join(lines)
