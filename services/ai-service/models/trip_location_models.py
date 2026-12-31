"""Current pickup/drop-off state and idempotent UI action records."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, FetchedValue, Float, ForeignKey, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.database import Base


class TripLocations(Base):
    """One mutable pickup/drop-off pair per chat session."""

    __tablename__ = "trip_locations"
    __mapper_args__ = {"eager_defaults": True}

    chat_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="WAITING_FOR_POINTS",
        server_default=text("'WAITING_FOR_POINTS'"),
    )

    pickup_query: Mapped[str | None] = mapped_column(Text)
    pickup_kind: Mapped[str | None] = mapped_column(String(32))
    pickup_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="MISSING", server_default=text("'MISSING'")
    )
    pickup_source: Mapped[str | None] = mapped_column(String(32))
    pickup_stated_locality: Mapped[str | None] = mapped_column(Text)
    pickup_needed_detail: Mapped[str | None] = mapped_column(Text)
    pickup_search_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    pickup_last_presented_generation: Mapped[int | None] = mapped_column(Integer)
    pickup_last_presented_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chat_messages.id", ondelete="SET NULL")
    )
    pickup_selected_candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True)
    )
    pickup_lat: Mapped[float | None] = mapped_column(Float(53))
    pickup_lng: Mapped[float | None] = mapped_column(Float(53))
    pickup_label: Mapped[str | None] = mapped_column(Text)
    pickup_error_code: Mapped[str | None] = mapped_column(String(64))
    pickup_candidates: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    pickup_gps_accuracy_m: Mapped[float | None] = mapped_column(Float(53))
    pickup_gps_captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    dropoff_query: Mapped[str | None] = mapped_column(Text)
    dropoff_kind: Mapped[str | None] = mapped_column(String(32))
    dropoff_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="MISSING", server_default=text("'MISSING'")
    )
    dropoff_source: Mapped[str | None] = mapped_column(String(32))
    dropoff_stated_locality: Mapped[str | None] = mapped_column(Text)
    dropoff_needed_detail: Mapped[str | None] = mapped_column(Text)
    dropoff_search_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    dropoff_last_presented_generation: Mapped[int | None] = mapped_column(Integer)
    dropoff_last_presented_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chat_messages.id", ondelete="SET NULL")
    )
    dropoff_selected_candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True)
    )
    dropoff_lat: Mapped[float | None] = mapped_column(Float(53))
    dropoff_lng: Mapped[float | None] = mapped_column(Float(53))
    dropoff_label: Mapped[str | None] = mapped_column(Text)
    dropoff_error_code: Mapped[str | None] = mapped_column(String(64))
    dropoff_candidates: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    dropoff_search_anchor_lat: Mapped[float | None] = mapped_column(Float(53))
    dropoff_search_anchor_lng: Mapped[float | None] = mapped_column(Float(53))
    dropoff_search_radius_m: Mapped[int | None] = mapped_column(Integer)

    pending_confirmation_version: Mapped[int | None] = mapped_column(Integer)
    pending_confirmation_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chat_messages.id", ondelete="SET NULL")
    )
    confirmed_version: Mapped[int | None] = mapped_column(Integer)
    confirmed_pickup_dropoff: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    quote_session_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    location_replacement_options: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(),
        # Replacement snapshots can change without advancing the trip version.
        onupdate=func.greatest(
            func.clock_timestamp(), text("trip_locations.updated_at + interval '1 microsecond'"),
        ),
        server_onupdate=FetchedValue(),
        nullable=False,
    )


class TripLocationAction(Base):
    """One rider UI gesture, keyed so retries cannot apply it twice."""

    __tablename__ = "trip_location_actions"

    chat_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("trip_locations.chat_session_id", ondelete="CASCADE"),
        primary_key=True,
    )
    action_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    action_type: Mapped[str] = mapped_column(String(40), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    request_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    expected_version: Mapped[int] = mapped_column(Integer, nullable=False)
    result_version: Mapped[int | None] = mapped_column(Integer)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    continuation_status: Mapped[str | None] = mapped_column(String(24))
    continuation_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chat_messages.id", ondelete="SET NULL")
    )
    continuation_retry_safe: Mapped[bool] = mapped_column(
        nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
        nullable=False,
    )
