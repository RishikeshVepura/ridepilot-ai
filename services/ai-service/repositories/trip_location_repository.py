"""Atomic persistence primitives for pickup and drop-off state.

Callers own the transaction. Load the row with ``for_update=True`` before a
mutation, then commit the point change and any UI action record together.
Provider I/O belongs outside that transaction and is guarded by generation.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.chat_models import ChatSession
from models.trip_location_models import TripLocationAction, TripLocations

Role = Literal["pickup", "dropoff"]
MAX_SAVED_CANDIDATES = 10
PICKUP_SEARCH_MOVE_THRESHOLD_M = 500.0


class TripLocationError(Exception):
    """Base exception for a rejected pickup/drop-off state change."""


class SessionMissing(TripLocationError):
    pass


class SessionNotOwned(TripLocationError):
    pass


class StateMissing(TripLocationError):
    pass


class StaleVersion(TripLocationError):
    def __init__(self, current_version: int) -> None:
        super().__init__(f"Pickup/drop-off version is now {current_version}")
        self.current_version = current_version


class InvalidTransition(TripLocationError):
    pass


class StaleReplacement(InvalidTransition):
    """The candidate card belongs to a superseded replacement search."""


class ActionConflict(TripLocationError):
    pass


def _role(role: str) -> Role:
    if role not in ("pickup", "dropoff"):
        raise ValueError("role must be pickup or dropoff")
    return role  # type: ignore[return-value]


def _coordinate(lat: float, lng: float) -> None:
    if not (math.isfinite(lat) and math.isfinite(lng)):
        raise ValueError("coordinates must be finite")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValueError("coordinates are outside latitude/longitude range")


def _fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _distance_m(lat_a: float, lng_a: float, lat_b: float, lng_b: float) -> float:
    """Great-circle distance between the original search center and a new pin."""
    lat1, lat2 = math.radians(lat_a), math.radians(lat_b)
    delta_lat = lat2 - lat1
    delta_lng = math.radians(lng_b - lng_a)
    chord = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lng / 2) ** 2
    )
    return 2 * 6_371_000 * math.asin(min(1.0, math.sqrt(chord)))


class TripLocationRepository:
    """Read locked state and mutate it inside a caller-owned transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_owned(
        self, chat_session_id: uuid.UUID, user_id: str, *, for_update: bool = False
    ) -> TripLocations:
        owner_statement = select(ChatSession.user_id).where(
            ChatSession.id == chat_session_id
        )
        if for_update:
            # Every mutation must lock chat_sessions before trip_locations.
            # Point edits also clear ChatSession.quote_session_id.
            owner_statement = owner_statement.with_for_update()
        owner = await self.session.scalar(owner_statement)
        if owner is None:
            raise SessionMissing("chat session not found")
        if owner != user_id:
            raise SessionNotOwned("chat session belongs to another user")
        statement = select(TripLocations).where(
            TripLocations.chat_session_id == chat_session_id
        )
        if for_update:
            statement = statement.with_for_update()
        row = await self.session.scalar(statement)
        if row is None:
            raise StateMissing("pickup/drop-off state has not been created")
        return row

    async def create_for_session(
        self, chat_session_id: uuid.UUID, user_id: str
    ) -> TripLocations:
        """Create version zero once; safe for competing first actions."""
        owner = await self.session.scalar(
            select(ChatSession.user_id)
            .where(ChatSession.id == chat_session_id)
            .with_for_update()
        )
        if owner is None:
            raise SessionMissing("chat session not found")
        if owner != user_id:
            raise SessionNotOwned("chat session belongs to another user")
        statement = (
            pg_insert(TripLocations)
            .values(chat_session_id=chat_session_id, user_id=user_id)
            .on_conflict_do_nothing(index_elements=[TripLocations.chat_session_id])
        )
        await self.session.execute(statement)
        return await self.get_owned(chat_session_id, user_id, for_update=True)

    @staticmethod
    def require_version(row: TripLocations, expected_version: int) -> None:
        if row.version != expected_version:
            raise StaleVersion(row.version)

    async def _invalidate_confirmation(self, row: TripLocations) -> None:
        row.location_replacement_options = None
        row.pending_confirmation_version = None
        row.pending_confirmation_message_id = None
        row.confirmed_version = None
        row.confirmed_pickup_dropoff = None
        row.quote_session_id = None
        await self.session.execute(
            update(ChatSession)
            .where(ChatSession.id == row.chat_session_id)
            .values(quote_session_id=None)
        )

    async def retire_quote_confirmation(self, row: TripLocations) -> None:
        """Keep selected points and require confirmation for a new quote search."""
        await self._invalidate_confirmation(row)
        row.version += 1
        self._update_status(row)

    @staticmethod
    def _update_status(row: TripLocations) -> None:
        row.status = (
            "AWAITING_CONFIRMATION"
            if row.pickup_status == "SELECTED" and row.dropoff_status == "SELECTED"
            else "WAITING_FOR_POINTS"
        )

    @staticmethod
    def _invalidate_nearby_dropoff(row: TripLocations) -> None:
        """Forget choices tied to an obsolete pickup-centered search."""
        row.dropoff_search_generation += 1
        row.dropoff_status = "NEEDS_REFRESH"
        row.dropoff_candidates = []
        row.dropoff_last_presented_generation = None
        row.dropoff_last_presented_message_id = None
        row.dropoff_needed_detail = None
        row.dropoff_error_code = "PICKUP_MOVED"
        row.dropoff_search_anchor_lat = None
        row.dropoff_search_anchor_lng = None
        row.dropoff_search_radius_m = None

    def _pickup_move_stales_nearby(
        self, row: TripLocations, lat: float, lng: float,
    ) -> bool:
        if (
            row.dropoff_status not in {"SEARCHING", "AWAITING_SELECTION"}
            or row.dropoff_search_anchor_lat is None
            or row.dropoff_search_anchor_lng is None
        ):
            return False
        radius = row.dropoff_search_radius_m or 20_000
        threshold = min(PICKUP_SEARCH_MOVE_THRESHOLD_M, radius * 0.05)
        if _distance_m(
            row.dropoff_search_anchor_lat, row.dropoff_search_anchor_lng,
            lat, lng,
        ) <= threshold:
            return False
        self._invalidate_nearby_dropoff(row)
        return True

    async def begin_search(
        self,
        row: TripLocations,
        role: Role,
        query: str,
        *,
        kind: str | None = None,
        stated_locality: str | None = None,
        search_anchor: tuple[float, float] | None = None,
        search_radius_m: int | None = None,
        expected_version: int | None = None,
    ) -> int:
        """Invalidate the old point and return the new search generation."""
        role = _role(role)
        if expected_version is not None:
            self.require_version(row, expected_version)
        if not query.strip():
            raise ValueError("query must not be empty")
        await self._invalidate_confirmation(row)
        setattr(row, f"{role}_query", query.strip())
        setattr(row, f"{role}_kind", kind)
        setattr(row, f"{role}_stated_locality", stated_locality)
        setattr(row, f"{role}_needed_detail", None)
        setattr(row, f"{role}_status", "SEARCHING")
        setattr(row, f"{role}_source", None)
        setattr(row, f"{role}_selected_candidate_id", None)
        setattr(row, f"{role}_lat", None)
        setattr(row, f"{role}_lng", None)
        setattr(row, f"{role}_label", None)
        setattr(row, f"{role}_error_code", None)
        setattr(row, f"{role}_candidates", [])
        setattr(row, f"{role}_last_presented_generation", None)
        setattr(row, f"{role}_last_presented_message_id", None)
        if role == "dropoff":
            row.dropoff_search_anchor_lat = search_anchor[0] if search_anchor else None
            row.dropoff_search_anchor_lng = search_anchor[1] if search_anchor else None
            row.dropoff_search_radius_m = search_radius_m if search_anchor else None
        generation = getattr(row, f"{role}_search_generation") + 1
        setattr(row, f"{role}_search_generation", generation)
        row.version += 1
        self._update_status(row)
        return generation

    def need_detail(
        self, row: TripLocations, role: Role, generation: int, detail: str
    ) -> bool:
        role = _role(role)
        if generation != getattr(row, f"{role}_search_generation") or getattr(row, f"{role}_status") != "SEARCHING":
            return False
        setattr(row, f"{role}_status", "NEEDS_DETAIL")
        setattr(row, f"{role}_needed_detail", detail)
        row.version += 1
        return True

    def save_candidates(
        self,
        row: TripLocations,
        role: Role,
        generation: int,
        candidates: list[dict[str, Any]],
        *,
        error_code: str | None = None,
    ) -> bool:
        """Store only current-generation results; never auto-select a point."""
        role = _role(role)
        if generation != getattr(row, f"{role}_search_generation") or getattr(row, f"{role}_status") != "SEARCHING":
            return False
        if len(candidates) > MAX_SAVED_CANDIDATES:
            raise ValueError("too many candidates")
        ids: set[str] = set()
        normalized: list[dict[str, Any]] = []
        for candidate in candidates:
            candidate_id = str(uuid.UUID(str(candidate["candidate_id"])))
            if candidate_id in ids:
                raise ValueError("candidate IDs must be unique")
            ids.add(candidate_id)
            if candidate["generation"] != generation:
                raise ValueError("candidate generation does not match search")
            lat, lng = float(candidate["lat"]), float(candidate["lng"])
            _coordinate(lat, lng)
            label = str(candidate["label"]).strip()
            if not label:
                raise ValueError("candidate label must not be empty")
            normalized.append(
                {**candidate, "candidate_id": candidate_id, "lat": lat, "lng": lng,
                 "label": label}
            )
        setattr(row, f"{role}_candidates", normalized)
        setattr(row, f"{role}_status", "AWAITING_SELECTION" if normalized else "LOOKUP_FAILED")
        setattr(row, f"{role}_error_code", error_code if not normalized else None)
        setattr(row, f"{role}_needed_detail", None)
        row.version += 1
        self._update_status(row)
        return True

    def begin_replacement_search(
        self, row: TripLocations, role: Role, query: str, *,
        kind: str | None, stated_locality: str | None,
    ) -> str:
        """Reserve a search without changing the selected trip or its version."""
        search_id = str(uuid.uuid4())
        row.location_replacement_options = {
            "search_id": search_id, "role": role, "trip_version": row.version,
            "query": query, "kind": kind, "stated_locality": stated_locality,
            "candidates": [],
        }
        return search_id

    @staticmethod
    def current_replacement_options(row: TripLocations) -> dict[str, Any] | None:
        options = row.location_replacement_options
        if options is not None and options["trip_version"] == row.version:
            return options
        return None

    async def select_candidate(
        self,
        row: TripLocations,
        role: Role,
        candidate_id: uuid.UUID,
        *,
        expected_version: int,
    ) -> bool:
        role = _role(role)
        self.require_version(row, expected_version)
        if getattr(row, f"{role}_status") != "AWAITING_SELECTION":
            raise InvalidTransition("this point has no current choices")
        generation = getattr(row, f"{role}_search_generation")
        candidate = next(
            (
                item for item in getattr(row, f"{role}_candidates")
                if item.get("candidate_id") == str(candidate_id)
                and item.get("generation") == generation
            ),
            None,
        )
        if candidate is None:
            raise InvalidTransition("candidate is no longer current")
        return await self._apply_candidate(row, role, candidate)

    async def apply_replacement(
        self, row: TripLocations, role: Role, candidate: dict[str, Any],
    ) -> bool:
        """Apply a replacement already checked against the current chat list."""
        for field in ("query", "kind", "stated_locality", "needed_detail",
                      "last_presented_generation", "last_presented_message_id"):
            setattr(row, f"{role}_{field}", None)
        setattr(row, f"{role}_candidates", [])
        setattr(row, f"{role}_search_generation", getattr(row, f"{role}_search_generation") + 1)
        if role == "pickup":
            row.pickup_gps_accuracy_m = None
            row.pickup_gps_captured_at = None
        return await self._apply_candidate(row, role, candidate)

    async def choose_replacement_candidate(
        self, row: TripLocations, role: Role, search_id: uuid.UUID, candidate_id: uuid.UUID,
        *, expected_version: int,
    ) -> bool:
        """Validate a browser choice from a displayed replacement list."""
        self.require_version(row, expected_version)
        options = self.current_replacement_options(row)
        if (options is None or options["role"] != role or options["search_id"] != str(search_id)
                or not options.get("question_id")):
            raise StaleReplacement("this replacement list is no longer current")
        candidate = next((item for item in options["candidates"]
                          if item["candidate_id"] == str(candidate_id)), None)
        if candidate is None:
            raise StaleReplacement("this replacement is no longer in the list")
        return await self.apply_replacement(row, role, candidate)

    async def _apply_candidate(
        self, row: TripLocations, role: Role, candidate: dict[str, Any],
    ) -> bool:
        await self._invalidate_confirmation(row)
        setattr(row, f"{role}_status", "SELECTED")
        setattr(row, f"{role}_selected_candidate_id", uuid.UUID(candidate["candidate_id"]))
        setattr(row, f"{role}_lat", candidate["lat"])
        setattr(row, f"{role}_lng", candidate["lng"])
        setattr(row, f"{role}_label", candidate["label"])
        setattr(row, f"{role}_source", candidate.get("source", "geocoding"))
        setattr(row, f"{role}_error_code", None)
        if role == "dropoff":
            row.dropoff_search_anchor_lat = None
            row.dropoff_search_anchor_lng = None
            row.dropoff_search_radius_m = None
        nearby_stale = (
            self._pickup_move_stales_nearby(row, candidate["lat"], candidate["lng"])
            if role == "pickup" else False
        )
        row.version += 1
        self._update_status(row)
        return nearby_stale

    async def set_point(
        self,
        row: TripLocations,
        role: Role,
        lat: float,
        lng: float,
        *,
        source: str,
        label: str | None = None,
        expected_version: int,
        gps_accuracy_m: float | None = None,
        gps_captured_at: datetime | None = None,
    ) -> bool:
        role = _role(role)
        self.require_version(row, expected_version)
        _coordinate(lat, lng)
        if gps_accuracy_m is not None and (
            not math.isfinite(gps_accuracy_m) or gps_accuracy_m < 0
        ):
            raise ValueError("GPS accuracy must be a nonnegative finite number")
        if source == "gps" and role != "pickup":
            raise InvalidTransition("browser GPS is only supported for pickup")
        await self._invalidate_confirmation(row)
        setattr(row, f"{role}_query", None)
        setattr(row, f"{role}_kind", None)
        setattr(row, f"{role}_status", "SELECTED")
        setattr(row, f"{role}_source", source)
        setattr(row, f"{role}_stated_locality", None)
        setattr(row, f"{role}_needed_detail", None)
        setattr(row, f"{role}_search_generation", getattr(row, f"{role}_search_generation") + 1)
        setattr(row, f"{role}_last_presented_generation", None)
        setattr(row, f"{role}_last_presented_message_id", None)
        setattr(row, f"{role}_selected_candidate_id", None)
        setattr(row, f"{role}_lat", lat)
        setattr(row, f"{role}_lng", lng)
        setattr(row, f"{role}_label", label or f"Pin at {lat:.6f}, {lng:.6f}")
        setattr(row, f"{role}_error_code", None)
        setattr(row, f"{role}_candidates", [])
        if role == "pickup":
            row.pickup_gps_accuracy_m = gps_accuracy_m if source == "gps" else None
            row.pickup_gps_captured_at = gps_captured_at if source == "gps" else None
        else:
            row.dropoff_search_anchor_lat = None
            row.dropoff_search_anchor_lng = None
            row.dropoff_search_radius_m = None
        nearby_stale = (
            self._pickup_move_stales_nearby(row, lat, lng)
            if role == "pickup" else False
        )
        row.version += 1
        self._update_status(row)
        return nearby_stale

    async def clear_point(
        self, row: TripLocations, role: Role, *, expected_version: int
    ) -> None:
        """Forget one endpoint without changing the other."""
        role = _role(role)
        self.require_version(row, expected_version)
        await self._invalidate_confirmation(row)
        for field in (
            "query", "kind", "source", "stated_locality", "needed_detail",
            "last_presented_generation", "last_presented_message_id",
            "selected_candidate_id", "lat", "lng",
            "label", "error_code",
        ):
            setattr(row, f"{role}_{field}", None)
        setattr(row, f"{role}_candidates", [])
        setattr(row, f"{role}_status", "MISSING")
        setattr(row, f"{role}_search_generation", getattr(row, f"{role}_search_generation") + 1)
        if role == "pickup":
            row.pickup_gps_accuracy_m = None
            row.pickup_gps_captured_at = None
            if (
                row.dropoff_status in {"SEARCHING", "AWAITING_SELECTION"}
                and row.dropoff_search_anchor_lat is not None
            ):
                self._invalidate_nearby_dropoff(row)
        else:
            row.dropoff_search_anchor_lat = None
            row.dropoff_search_anchor_lng = None
            row.dropoff_search_radius_m = None
        row.version += 1
        self._update_status(row)

    def confirm_points(self, row: TripLocations, *, expected_version: int) -> None:
        """Copy selected points; chat-question binding is checked by the service."""
        self.require_version(row, expected_version)
        if row.status == "CONFIRMED":
            return
        if row.pickup_status != "SELECTED" or row.dropoff_status != "SELECTED":
            raise InvalidTransition("both pickup and drop-off must be selected")
        snapshot: dict[str, dict[str, Any]] = {}
        for role in ("pickup", "dropoff"):
            lat = getattr(row, f"{role}_lat")
            lng = getattr(row, f"{role}_lng")
            label = getattr(row, f"{role}_label")
            if lat is None or lng is None or not label:
                raise InvalidTransition(f"{role} is missing coordinates or label")
            _coordinate(lat, lng)
            snapshot[role] = {"lat": lat, "lng": lng, "label": label}
        row.confirmed_pickup_dropoff = snapshot
        row.location_replacement_options = None
        row.pending_confirmation_version = None
        row.pending_confirmation_message_id = None
        row.version += 1
        row.confirmed_version = row.version
        row.status = "CONFIRMED"

    async def get_or_create_action(
        self,
        chat_session_id: uuid.UUID,
        action_id: uuid.UUID,
        action_type: str,
        request_payload: dict[str, Any],
        expected_version: int,
    ) -> tuple[TripLocationAction, bool]:
        """Claim one action ID; caller locks state before applying the gesture."""
        fingerprint = _fingerprint(request_payload)
        statement = (
            pg_insert(TripLocationAction)
            .values(
                chat_session_id=chat_session_id,
                action_id=action_id,
                action_type=action_type,
                request_fingerprint=fingerprint,
                request_payload=request_payload,
                expected_version=expected_version,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    TripLocationAction.chat_session_id,
                    TripLocationAction.action_id,
                ]
            )
            .returning(TripLocationAction.action_id)
        )
        created = (await self.session.scalar(statement)) is not None
        action = await self.session.get(
            TripLocationAction, (chat_session_id, action_id)
        )
        assert action is not None
        if (
            action.action_type != action_type
            or action.request_fingerprint != fingerprint
            or action.expected_version != expected_version
        ):
            raise ActionConflict("action ID was reused with different content")
        return action, created
