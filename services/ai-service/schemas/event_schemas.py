"""Internal background-event envelopes (Quote/Booking Service -> AI Service).

These define the validated shapes accepted at POST /internal/events. The bodies
arrive over HTTP from other services and are treated as UNTRUSTED input: every
field is validated here before the event consumer (services.event_service) acts
on it. ORM/state remains owned by the producing services; the AI Service only
routes these into per-session SSE streams and persists its own spoken chat
messages.
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel


class BookingEventEnvelope(BaseModel):
    """Envelope for a booking lifecycle event posted to /internal/events.

    Covers the Booking Service milestones (DRIVER_ASSIGNED, DRIVER_ARRIVING,
    RIDE_STARTED, RIDE_COMPLETED, cancellation, etc. — see booking-service
    BookingEventType) so the AI Service can push ``booking_update`` and spoken
    ``ride_status`` events (Requirement 6.3). ``chat_session_id`` may be None when
    the booking is not linked to a chat session, in which case the event is a
    no-op. ``status`` is optional; when omitted the consumer derives it from the
    event type. ``payload`` carries any extra producer detail and is not
    interpreted here.

    NOTE: the Booking Service does not yet POST these events; this schema defines
    the contract the consumer handles when that producer is wired up.
    """

    event_type: str
    user_id: str
    chat_session_id: uuid.UUID | None = None
    booking_id: uuid.UUID
    status: str | None = None
    payload: dict[str, Any] | None = None
