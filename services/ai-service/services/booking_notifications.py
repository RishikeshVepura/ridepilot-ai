"""Pure mapping from booking lifecycle events to browser updates."""

from __future__ import annotations

from dataclasses import dataclass

_STATUS = {
    "BOOKING_CREATED": "CREATED",
    "FINAL_PRICE_VERIFIED": "FINAL_PRICE_VERIFIED",
    "BOOKING_CONFIRMED": "CONFIRMED",
    "DRIVER_ASSIGNED": "DRIVER_ASSIGNED",
    "DRIVER_ARRIVING": "DRIVER_ARRIVING",
    "RIDE_STARTED": "RIDE_STARTED",
    "RIDE_COMPLETED": "RIDE_COMPLETED",
    "BOOKING_CANCELLED": "CANCELLED",
    "BOOKING_FAILED": "FAILED",
}
BOOKING_EVENT_TYPES = frozenset(_STATUS)

_SPOKEN = {
    "DRIVER_ASSIGNED": "Your driver has been assigned.",
    "DRIVER_ARRIVING": "Your driver is arriving.",
    "RIDE_STARTED": "Your ride has started.",
    "RIDE_COMPLETED": "Your ride is complete.",
    "BOOKING_CANCELLED": "Your ride has been cancelled.",
}


@dataclass(frozen=True)
class BookingNotificationDecision:
    """Updates produced by one booking event."""

    booking_update: bool
    status: str | None
    spoken_message: str | None


def decide_booking_notification(
    event_type: str, status: str | None = None
) -> BookingNotificationDecision:
    """Use the event's status, falling back to its known lifecycle mapping."""
    resolved = status or _STATUS.get(event_type)
    return BookingNotificationDecision(
        booking_update=resolved is not None,
        status=resolved,
        spoken_message=_SPOKEN.get(event_type),
    )
