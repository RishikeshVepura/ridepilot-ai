"""Shared pickup and drop-off workflow used by future agent tools and UI routes.

Each state change owns a short database transaction. Geoapify calls happen
between transactions, and their results are accepted only for the current
search generation. The service never chooses a provider result for the rider.
"""

from __future__ import annotations

import logging
import math
import re
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy import select

from core.geoapify_config import DEFAULT_NEARBY_RADIUS_M
from core.obs import truncate
from integrations.geoapify_client import (
    GeoapifyCity,
    GeoapifyClient,
    GeoapifyError,
    GeoapifyPlace,
)
from models.trip_location_models import TripLocations
from models.chat_models import ChatMessage, MessageRole
from repositories.trip_location_repository import (
    InvalidTransition,
    Role,
    TripLocationRepository,
)
from repositories.agent_steer_repository import AgentSteerRepository

logger = logging.getLogger("ai-service.location")

PlaceKind = Literal["restaurant", "shop"]
PinSource = Literal["gps", "manual_pin", "typed_coordinates"]
MAX_QUERY_CHARS = 256
MAX_LOCALITY_CHARS = 128
UNSUITABLE_ENDPOINT_TYPES = frozenset({
    "unknown", "street", "suburb", "district", "postcode", "city",
    "county", "state", "country", "locality",
})
COORDINATE_QUERY = re.compile(
    r"^\s*\(?\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*\)?\s*$"
)
ADDRESS_QUERY = re.compile(r"^\s*\d+[A-Za-z]?(?:[-/]\d+)?\s+[^,]+,")
INCOMPLETE_STREET_QUERY = re.compile(
    r"^\d+[A-Za-z]?(?:[-/]\d+)?\s+.+\s+"
    r"(?:st|street|ave|avenue|rd|road|dr|drive|blvd|boulevard|ln|lane|"
    r"ct|court|pl|place|pkwy|parkway|way|ter|terrace|cir|circle|hwy|highway)\.?$",
    re.I,
)
PICKUP_AREA_ANSWERS = frozenset({
    "near me", "nearby", "use my pickup", "use current location",
    "use my current location", "my current location",
})
CONFIRMATION_REPLIES = frozenset({
    "yes", "yes confirm", "confirm", "confirm pickup and dropoff",
    "confirm pickup and drop off", "pickup and dropoff are correct",
    "pickup and drop off are correct", "looks good",
})
NUMBERED_REPLACEMENT_REPLY = re.compile(
    r"(?:(?:please )?(?:switch to|change to|use|choose|pick|select|go with|take|"
    r"i['’]ll take|i want|let['’]s go with) )?"
    r"(?:(?P<role>pickup|pick up|dropoff|drop off|drop-off|destination) )?"
    r"(?:option |number |#)?(?P<number>10|[1-9]|one|two|three|four|five|six|seven|eight|nine|ten)"
    r"(?: please)?[.!]?", re.I,
)
OPTION_WORDS = "one two three four five six seven eight nine ten".split()


@dataclass(frozen=True)
class LocationOutcome:
    role: Role
    status: str
    trip_status: str
    version: int
    generation: int
    candidates: tuple[dict[str, Any], ...]
    needed_detail: str | None
    error_code: str | None
    locality_options: tuple[str, ...] = ()
    stale: bool = False
    replacement_search_id: str | None = None
    replacement_detail_query: str | None = None


def _role(role: str) -> Role:
    if role not in {"pickup", "dropoff"}:
        raise ValueError("role must be pickup or dropoff")
    return role  # type: ignore[return-value]


def _text(value: str, *, name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ValueError(f"{name} must be 1 to {maximum} characters")
    return value.strip()


def _coords(lat: float, lng: float) -> None:
    if (
        isinstance(lat, bool) or isinstance(lng, bool)
        or not math.isfinite(lat) or not math.isfinite(lng)
        or not -90 <= lat <= 90 or not -180 <= lng <= 180
    ):
        raise ValueError("invalid latitude or longitude")


def _selected_pickup_center(row: TripLocations) -> tuple[float, float] | None:
    if row.pickup_status != "SELECTED" or row.pickup_lat is None or row.pickup_lng is None:
        return None
    try:
        _coords(row.pickup_lat, row.pickup_lng)
    except ValueError:
        return None
    return row.pickup_lat, row.pickup_lng


def _outcome(
    row: TripLocations, role: Role, *, locality_options: tuple[str, ...] = (),
    stale: bool = False,
) -> LocationOutcome:
    return LocationOutcome(
        role=role,
        status=getattr(row, f"{role}_status"),
        trip_status=row.status,
        version=row.version,
        generation=getattr(row, f"{role}_search_generation"),
        candidates=tuple(
            {key: value for key, value in item.items() if key != "provider_id"}
            for item in getattr(row, f"{role}_candidates")
        ),
        needed_detail=getattr(row, f"{role}_needed_detail"),
        error_code=getattr(row, f"{role}_error_code"),
        locality_options=locality_options,
        stale=stale,
    )


def _point_snapshot(row: TripLocations, role: Role) -> dict[str, Any]:
    return {
        "query": getattr(row, f"{role}_query"),
        "kind": getattr(row, f"{role}_kind"),
        "status": getattr(row, f"{role}_status"),
        "source": getattr(row, f"{role}_source"),
        "stated_locality": getattr(row, f"{role}_stated_locality"),
        "needed_detail": getattr(row, f"{role}_needed_detail"),
        "search_generation": getattr(row, f"{role}_search_generation"),
        "last_presented_generation": getattr(row, f"{role}_last_presented_generation"),
        "last_presented_message_id": str(getattr(row, f"{role}_last_presented_message_id"))
        if getattr(row, f"{role}_last_presented_message_id") else None,
        "selected_candidate_id": str(getattr(row, f"{role}_selected_candidate_id"))
        if getattr(row, f"{role}_selected_candidate_id") else None,
        "lat": getattr(row, f"{role}_lat"),
        "lng": getattr(row, f"{role}_lng"),
        "label": getattr(row, f"{role}_label"),
        "error_code": getattr(row, f"{role}_error_code"),
        "candidates": [
            {key: value for key, value in item.items() if key != "provider_id"}
            for item in getattr(row, f"{role}_candidates")
        ],
    }


def location_snapshot(row: TripLocations) -> dict[str, Any]:
    """Return the same UI-safe draft shape for reads, actions, and SSE."""
    next_actions: list[dict[str, str]] = []
    for role in ("pickup", "dropoff"):
        if getattr(row, f"{role}_status") == "AWAITING_SELECTION":
            next_actions.append({"type": "select_candidate", "role": role})
    if (row.status != "CONFIRMED" and row.pickup_status == "SELECTED"
            and row.dropoff_status == "SELECTED"):
        next_actions.append({"type": "confirm_pickup_dropoff"})
    replacement = TripLocationRepository.current_replacement_options(row)
    replacement_options = None
    if replacement and replacement.get("question_id") and replacement["candidates"]:
        replacement_options = {
            "role": replacement["role"],
            "search_id": replacement["search_id"],
            "message_id": replacement["question_id"],
            "candidates": [
                {key: candidate[key] for key in ("candidate_id", "ordinal", "label", "lat", "lng")}
                for candidate in replacement["candidates"]
            ],
        }
    return {
        "chat_session_id": str(row.chat_session_id),
        "version": row.version,
        "updated_at": row.updated_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
        "status": row.status,
        "pickup": {
            **_point_snapshot(row, "pickup"),
            "gps_accuracy_m": row.pickup_gps_accuracy_m,
            "gps_captured_at": row.pickup_gps_captured_at.isoformat()
            if row.pickup_gps_captured_at else None,
        },
        "dropoff": _point_snapshot(row, "dropoff"),
        "confirmed_version": row.confirmed_version,
        "confirmed_pickup_dropoff": row.confirmed_pickup_dropoff,
        "pending_confirmation_version": row.pending_confirmation_version,
        "replacement_options": replacement_options,
        "next_actions": next_actions,
    }


def _candidate(place: GeoapifyPlace, generation: int, ordinal: int) -> dict[str, Any]:
    return {
        "candidate_id": str(uuid.uuid4()),
        "generation": generation,
        "ordinal": ordinal,
        "label": place.label,
        "lat": place.lat,
        "lng": place.lng,
        "city": place.city,
        "state": place.state,
        "country": place.country,
        "result_type": place.result_type,
        "source": place.source,
        "provider": "geoapify",
        "provider_id": place.provider_id,
    }


def _eligible(places: list[GeoapifyPlace], city: GeoapifyCity | None) -> list[GeoapifyPlace]:
    allowed: list[GeoapifyPlace] = []
    for place in places:
        if place.result_type.casefold() in UNSUITABLE_ENDPOINT_TYPES:
            continue
        if city is not None and place.city is not None:
            if place.city.casefold() != city.city.casefold():
                continue
        allowed.append(place)
    return allowed


def _normalized_venue_name(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold())


async def _current_reply_to_question(
    session: AsyncSession, chat_session_id: uuid.UUID,
    question_id: uuid.UUID, rider_message_id: uuid.UUID,
) -> ChatMessage | None:
    """Return the current rider reply only when it follows this exact question."""
    question = await session.get(ChatMessage, question_id)
    rider_message = await session.get(ChatMessage, rider_message_id)
    if (
        question is None or rider_message is None
        or question.chat_session_id != chat_session_id
        or question.role != MessageRole.ASSISTANT.value
        or rider_message.chat_session_id != chat_session_id
        or rider_message.role != MessageRole.USER.value
        or rider_message.created_at <= question.created_at
    ):
        return None
    latest_assistant = await session.scalar(
        select(ChatMessage.id)
        .where(ChatMessage.chat_session_id == chat_session_id,
               ChatMessage.role == MessageRole.ASSISTANT.value)
        .order_by(ChatMessage.created_at.desc()).limit(1)
    )
    latest_rider = await session.scalar(
        select(ChatMessage.id)
        .where(ChatMessage.chat_session_id == chat_session_id,
               ChatMessage.role == MessageRole.USER.value)
        .order_by(ChatMessage.created_at.desc()).limit(1)
    )
    return rider_message if (
        latest_assistant == question_id and latest_rider == rider_message_id
    ) else None


class LocationService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        provider: GeoapifyClient,
    ) -> None:
        self.session_factory = session_factory
        self.provider = provider

    async def get_snapshot(
        self, chat_session_id: uuid.UUID, user_id: str
    ) -> dict[str, Any]:
        """Read the current UI/agent-safe draft for an owned chat session."""
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.create_for_session(chat_session_id, user_id)
                return location_snapshot(row)

    async def save_agent_question(
        self, chat_session_id: uuid.UUID, user_id: str, question: str,
        *, purpose: str | None, role: Role | None, expected_version: int,
        replacement_search_id: str | None = None,
    ) -> uuid.UUID:
        """Save a question and its location binding before showing it to the rider."""
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.create_for_session(chat_session_id, user_id)
                repo.require_version(row, expected_version)
                if purpose == "pickup_dropoff_confirmation":
                    if row.pickup_status != "SELECTED" or row.dropoff_status != "SELECTED":
                        raise InvalidTransition("both points must be selected before asking for confirmation")
                replacement = None
                if replacement_search_id is not None:
                    replacement = repo.current_replacement_options(row)
                    if (replacement is None or replacement["search_id"] != replacement_search_id
                            or replacement["role"] != role):
                        raise InvalidTransition("this replacement search is no longer current")
                    valid_question = (
                        purpose == "candidate_selection" and replacement["candidates"]
                    ) or (
                        purpose == "location_detail" and replacement.get("needed_detail")
                    )
                    if not valid_question:
                        raise InvalidTransition("this question does not match the replacement search")
                elif purpose == "candidate_selection" and (
                    role is None or getattr(row, f"{role}_status") != "AWAITING_SELECTION"
                ):
                    raise InvalidTransition("there is no current candidate list for this point")
                for point_role in ("pickup", "dropoff"):
                    setattr(row, f"{point_role}_last_presented_message_id", None)
                message = ChatMessage(
                    chat_session_id=chat_session_id,
                    role=MessageRole.ASSISTANT.value,
                    content=question,
                )
                session.add(message)
                await session.flush()
                if replacement is not None:
                    row.location_replacement_options = {**replacement, "question_id": str(message.id)}
                elif purpose == "candidate_selection":
                    setattr(row, f"{role}_last_presented_generation", getattr(row, f"{role}_search_generation"))
                    setattr(row, f"{role}_last_presented_message_id", message.id)
                row.pending_confirmation_message_id = (
                    message.id if purpose == "pickup_dropoff_confirmation" else None
                )
                row.pending_confirmation_version = (
                    row.version if purpose == "pickup_dropoff_confirmation" else None
                )
                return message.id

    async def select_presented_number(
        self, chat_session_id: uuid.UUID, user_id: str, role: Role,
        option_number: int, *, expected_version: int,
        user_message_id: uuid.UUID,
    ) -> LocationOutcome:
        role = _role(role)
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.get_owned(chat_session_id, user_id, for_update=True)
                repo.require_version(row, expected_version)
                options = repo.current_replacement_options(row)
                if options is not None and options["role"] == role:
                    stale_nearby = await self._select_replacement_from_chat(
                        session, repo, row, role, options, option_number, user_message_id,
                    )
                else:
                    stale_nearby = await self._select_initial_point_from_chat(
                        session, repo, row, role, option_number, user_message_id,
                    )
                if stale_nearby:
                    await AgentSteerRepository(self.session_factory).enqueue(
                        session, chat_session_id=chat_session_id,
                        event_type="location_nearby_search_stale",
                        source_key=f"chat-location-selection:{chat_session_id}:{row.version}",
                        coalesce_key="nearby-dropoff-search",
                        payload={"version": row.version},
                    )
                return _outcome(row, role)

    async def _select_initial_point_from_chat(
        self, session: AsyncSession, repo: TripLocationRepository, row: TripLocations,
        role: Role, option_number: int, user_message_id: uuid.UUID,
    ) -> bool:
        if (
            getattr(row, f"{role}_status") != "AWAITING_SELECTION"
            or getattr(row, f"{role}_last_presented_generation")
            != getattr(row, f"{role}_search_generation")
        ):
            raise InvalidTransition("these choices were not presented or are no longer current")
        question_id = getattr(row, f"{role}_last_presented_message_id")
        if question_id is None or await _current_reply_to_question(
            session, row.chat_session_id, question_id, user_message_id,
        ) is None:
            raise InvalidTransition("the numbered choice no longer answers the current question")
        candidate = next((item for item in getattr(row, f"{role}_candidates")
                          if item.get("ordinal") == option_number), None)
        if candidate is None:
            raise InvalidTransition("that option number is not in the current list")
        return await repo.select_candidate(
            row, role, uuid.UUID(candidate["candidate_id"]), expected_version=row.version,
        )

    async def _select_replacement_from_chat(
        self, session: AsyncSession, repo: TripLocationRepository, row: TripLocations,
        role: Role, options: dict[str, Any], option_number: int, user_message_id: uuid.UUID,
    ) -> bool:
        question_id = options.get("question_id")
        reply = await _current_reply_to_question(
            session, row.chat_session_id, uuid.UUID(question_id), user_message_id,
        ) if question_id else None
        text = " ".join(reply.content.casefold().split()) if reply else ""
        match = NUMBERED_REPLACEMENT_REPLY.fullmatch(text)
        if match is None:
            raise InvalidTransition(
                "a current, explicit replacement number is required; "
                "ask to see the alternatives again before choosing"
            )
        stated_role = match["role"]
        if stated_role is not None and (
            ("pickup" if stated_role.startswith("pick") else "dropoff") != role
        ):
            raise InvalidTransition(
                "the replacement point must match the rider's reply; "
                "ask to see the alternatives again before choosing"
            )
        value = match["number"]
        reply_number = int(value) if value.isdigit() else OPTION_WORDS.index(value) + 1
        if reply_number != option_number:
            raise InvalidTransition(
                "the replacement number must match the rider's reply; "
                "ask to see the alternatives again before choosing"
            )
        candidate = next((item for item in options["candidates"]
                          if item["ordinal"] == option_number), None)
        if candidate is None:
            raise InvalidTransition(
                "that choice is outside the replacement list; "
                "ask to see the alternatives again before choosing"
            )
        return await repo.apply_replacement(row, role, candidate)

    async def confirm_from_chat(
        self, chat_session_id: uuid.UUID, user_id: str,
        user_message_id: uuid.UUID, *, expected_version: int,
    ) -> LocationOutcome:
        """Confirm only the current explicit answer to a bound assistant question."""
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.get_owned(chat_session_id, user_id, for_update=True)
                repo.require_version(row, expected_version)
                question_id = row.pending_confirmation_message_id
                if question_id is None or row.pending_confirmation_version != row.version:
                    raise InvalidTransition("there is no current pickup and drop-off confirmation question")
                rider_message = await _current_reply_to_question(
                    session, chat_session_id, question_id, user_message_id,
                )
                if (
                    rider_message is None
                    or rider_message.content.strip().casefold().rstrip(".!?")
                    not in CONFIRMATION_REPLIES
                ):
                    raise InvalidTransition("the rider has not accepted the current pickup and drop-off question")
                repo.confirm_points(row, expected_version=expected_version)
                return _outcome(row, "dropoff")

    async def search_point(
        self,
        chat_session_id: uuid.UUID,
        user_id: str,
        role: Role,
        query: str,
        *,
        stated_locality: str | None = None,
        kind: PlaceKind | None = None,
        expected_version: int | None = None,
        preserve_selected: bool = False,
        resume_replacement_id: str | None = None,
    ) -> LocationOutcome:
        role = _role(role)
        query = _text(query, name="query", maximum=MAX_QUERY_CHARS)
        if stated_locality is not None:
            stated_locality = _text(
                stated_locality, name="locality", maximum=MAX_LOCALITY_CHARS
            )
        if kind is not None and kind not in {"restaurant", "shop"}:
            raise ValueError("unsupported place kind")
        is_street_address = bool(ADDRESS_QUERY.match(query))
        is_street_only = bool(INCOMPLETE_STREET_QUERY.fullmatch(query))
        if is_street_address:
            kind = None
        elif kind is not None and stated_locality is None and "," in query:
            raise ValueError(
                "separate the place name from its stated locality before searching"
            )

        coordinate_match = COORDINATE_QUERY.fullmatch(query)
        if coordinate_match:
            lat, lng = map(float, coordinate_match.groups())
            _coords(lat, lng)

        can_search_nearby = stated_locality is None and not is_street_address and (
            kind is not None or ("," not in query and not is_street_only)
        )
        replacement_id = None
        selected_center = None
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.create_for_session(chat_session_id, user_id)
                if expected_version is not None:
                    repo.require_version(row, expected_version)
                if resume_replacement_id is not None:
                    replacement = repo.current_replacement_options(row)
                    if replacement is None or replacement["search_id"] != resume_replacement_id:
                        raise InvalidTransition("this replacement search is no longer current")
                pickup_center = _selected_pickup_center(row) if role == "dropoff" else None
                if preserve_selected and getattr(row, f"{role}_status") == "SELECTED":
                    if is_street_only:
                        kind = None
                        can_search_nearby = False
                    selected_center = (getattr(row, f"{role}_lat"), getattr(row, f"{role}_lng"))
                    replacement_id = repo.begin_replacement_search(
                        row, role, query, kind=kind, stated_locality=stated_locality,
                    )
                if coordinate_match and (role == "pickup" or pickup_center is not None):
                    if replacement_id is not None:
                        candidate = {
                            "candidate_id": str(uuid.uuid4()), "ordinal": 1,
                            "label": f"Pin at {lat:.6f}, {lng:.6f}",
                            "lat": lat, "lng": lng, "source": "typed_coordinates",
                        }
                        candidates = [candidate] if (lat, lng) != selected_center else []
                        return self._finish_replacement(
                            repo, row, role, replacement_id, candidates,
                            error_code=None if candidates else "NO_MATCH",
                        )
                    await repo.set_point(
                        row, role, lat, lng, source="typed_coordinates",
                        expected_version=row.version,
                    )
                    return _outcome(row, role)
                nearby_anchor = (selected_center or pickup_center) if can_search_nearby else None
                nearby_radius_m = getattr(
                    getattr(self.provider, "settings", None),
                    "nearby_radius_m", DEFAULT_NEARBY_RADIUS_M,
                )
                if replacement_id is None:
                    generation = await repo.begin_search(
                        row, role, query, kind=kind, stated_locality=stated_locality,
                        search_anchor=nearby_anchor,
                        search_radius_m=nearby_radius_m if nearby_anchor else None,
                        expected_version=expected_version,
                    )
                else:
                    generation = getattr(row, f"{role}_search_generation") + 1
                detail = None
                if role == "dropoff" and pickup_center is None:
                    detail = "pickup_required"
                elif stated_locality is None and nearby_anchor is None and not is_street_address:
                    detail = "locality_or_pickup"
                if detail is not None:
                    if replacement_id is not None:
                        return self._finish_replacement(
                            repo, row, role, replacement_id, [], needed_detail=detail,
                        )
                    repo.need_detail(row, role, generation, detail)
                    return _outcome(row, role)

        city: GeoapifyCity | None = None
        try:
            if stated_locality is not None:
                logger.info("City lookup started: %s", truncate({
                    "chat_session_id": str(chat_session_id), "role": role,
                    "generation": generation, "query": stated_locality,
                }))
                cities = await self.provider.resolve_cities(stated_locality)
                logger.info("City lookup completed: %s", truncate({
                    "chat_session_id": str(chat_session_id), "role": role,
                    "generation": generation, "query": stated_locality,
                    "match_count": len(cities),
                    "cities": [
                        {"label": item.label, "city": item.city,
                         "state": item.state, "country": item.country}
                        for item in cities
                    ],
                    "next_step": (
                        "places_search" if kind is not None else "forward_search"
                    ) if len(cities) == 1 else "needs_city_detail",
                }, limit=12000))
                if len(cities) != 1:
                    detail = "locality_not_found" if not cities else "ambiguous_locality"
                    return await self._save_detail(
                        chat_session_id, user_id, role, generation, detail,
                        tuple(city.label for city in cities),
                        replacement_id=replacement_id,
                    )
                city = cities[0]

            if kind is not None:
                places = await self.provider.search_places(
                    query, kind, city_place_id=city.place_id if city else None,
                    center=nearby_anchor if replacement_id is not None else pickup_center,
                    **({"radius_m": nearby_radius_m} if replacement_id and nearby_anchor else {}),
                )
                if not places and city is not None:
                    places = await self.provider.search_forward(
                        f"{query}, {stated_locality}", city_place_id=city.place_id
                    )
            elif nearby_anchor is not None:
                places = await self.provider.search_forward(
                    query, center=nearby_anchor, radius_m=nearby_radius_m,
                )
            else:
                search_text = (
                    f"{query}, {stated_locality}"
                    if replacement_id is not None and is_street_only and city is not None
                    else query
                )
                places = await self.provider.search_forward(
                    search_text, city_place_id=city.place_id if city else None,
                )
            eligible = _eligible(places, city)
            if nearby_anchor is not None and kind is None:
                name = _normalized_venue_name(query)
                eligible = [
                    item for item in eligible
                    if name and _normalized_venue_name(item.name or item.label.partition(",")[0]) == name
                ]
                if not eligible:
                    return await self._save_detail(
                        chat_session_id, user_id, role, generation, "unclear_venue",
                        replacement_id=replacement_id,
                    )
            error_code = (
                None if eligible else "LOW_PRECISION" if places else "NO_MATCH"
            )
            if selected_center is not None:
                eligible = [item for item in eligible if (item.lat, item.lng) != selected_center]
                if not eligible and error_code is None:
                    error_code = "NO_MATCH"
            candidates = [
                _candidate(place, generation, ordinal)
                for ordinal, place in enumerate(eligible[:10], start=1)
            ]
        except GeoapifyError as error:
            logger.warning("Location lookup failed: %s", truncate({
                "chat_session_id": str(chat_session_id), "role": role,
                "generation": generation, "error_code": error.code,
            }))
            candidates = []
            error_code = {
                "RATE_LIMITED": "GEOAPIFY_RATE_LIMITED",
                "NOT_CONFIGURED": "GEOAPIFY_NOT_CONFIGURED",
                "MALFORMED_RESPONSE": "GEOAPIFY_MALFORMED_RESPONSE",
                "UPSTREAM_UNAVAILABLE": "GEOAPIFY_UNAVAILABLE",
            }[error.code]

        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.get_owned(chat_session_id, user_id, for_update=True)
                if replacement_id is not None:
                    return self._finish_replacement(
                        repo, row, role, replacement_id, candidates, error_code=error_code,
                    )
                saved = repo.save_candidates(
                    row, role, generation, candidates, error_code=error_code
                )
                return _outcome(row, role, stale=not saved)

    @staticmethod
    def _finish_replacement(
        repo: TripLocationRepository, row: TripLocations, role: Role, search_id: str,
        candidates: list[dict[str, Any]], *, needed_detail: str | None = None,
        error_code: str | None = None, locality_options: tuple[str, ...] = (),
    ) -> LocationOutcome:
        options = repo.current_replacement_options(row)
        if options is None or options["search_id"] != search_id:
            return _outcome(row, role, stale=True)
        needs_replacement_detail = needed_detail is not None and needed_detail != "pickup_required"
        row.location_replacement_options = (
            {**options, "candidates": candidates, "needed_detail": needed_detail}
            if candidates or needs_replacement_detail else None
        )
        status = "AWAITING_SELECTION" if candidates else (
            "NEEDS_DETAIL" if needed_detail else "LOOKUP_FAILED"
        )
        return replace(
            _outcome(row, role), status=status, candidates=tuple(candidates),
            needed_detail=needed_detail, error_code=error_code,
            locality_options=locality_options, replacement_search_id=search_id,
            replacement_detail_query=options["query"] if needs_replacement_detail else None,
        )

    async def _save_detail(
        self,
        chat_session_id: uuid.UUID,
        user_id: str,
        role: Role,
        generation: int,
        detail: str,
        options: tuple[str, ...] = (),
        *, replacement_id: str | None = None,
    ) -> LocationOutcome:
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.get_owned(chat_session_id, user_id, for_update=True)
                if replacement_id is not None:
                    return self._finish_replacement(
                        repo, row, role, replacement_id, [], needed_detail=detail,
                        locality_options=options,
                    )
                saved = repo.need_detail(row, role, generation, detail)
                return _outcome(
                    row, role, locality_options=options if saved else (),
                    stale=not saved,
                )

    async def provide_detail(
        self,
        chat_session_id: uuid.UUID,
        user_id: str,
        role: Role,
        answer: str,
        *,
        expected_version: int | None = None,
        user_message_id: uuid.UUID | None = None,
    ) -> LocationOutcome:
        role = _role(role)
        answer = _text(answer, name="detail answer", maximum=MAX_LOCALITY_CHARS)
        async with self.session_factory() as session:
            repo = TripLocationRepository(session)
            row = await repo.get_owned(chat_session_id, user_id)
            if expected_version is not None:
                repo.require_version(row, expected_version)
            replacement = repo.current_replacement_options(row)
            replacement_id = None
            replacement_detail = None
            if replacement and replacement["role"] == role and replacement.get("needed_detail"):
                question_id = replacement.get("question_id")
                reply = await _current_reply_to_question(
                    session, chat_session_id, uuid.UUID(question_id), user_message_id,
                ) if question_id and user_message_id is not None else None
                if reply is None or reply.content.strip().casefold() != answer.casefold():
                    raise InvalidTransition("the city must come from the rider's reply to the replacement question")
                query = replacement["query"]
                kind = replacement["kind"]
                old_locality = replacement["stated_locality"]
                replacement_id = replacement["search_id"]
                replacement_detail = replacement["needed_detail"]
                answer = reply.content.strip()
            elif row.status == "CONFIRMED" or getattr(row, f"{role}_status") != "NEEDS_DETAIL":
                raise InvalidTransition("there is no saved detail question for this point")
            else:
                query = getattr(row, f"{role}_query")
                kind = getattr(row, f"{role}_kind")
                old_locality = getattr(row, f"{role}_stated_locality")
            version = row.version
            pickup_required = role == "dropoff" and _selected_pickup_center(row) is None
        if pickup_required:
            # A destination-detail answer cannot supply or select the missing
            # pickup, and must not overwrite the saved destination locality.
            return await self.search_point(
                chat_session_id, user_id, role, query,
                stated_locality=old_locality, kind=kind,
                expected_version=expected_version if expected_version is not None else version,
            )
        if answer.casefold().rstrip(" .!?") in PICKUP_AREA_ANSWERS:
            if kind is None:
                raise InvalidTransition("a locality is required for this search")
            locality = None
        else:
            locality = (
                f"{old_locality}, {answer}"
                if replacement_detail in {None, "ambiguous_locality"}
                and old_locality and answer.casefold() not in old_locality.casefold()
                and old_locality.casefold() not in answer.casefold()
                else answer
            )
        return await self.search_point(
            chat_session_id, user_id, role, query,
            stated_locality=locality, kind=kind,
            expected_version=expected_version if expected_version is not None else version,
            preserve_selected=replacement_id is not None,
            resume_replacement_id=replacement_id,
        )

    async def select_candidate(
        self,
        chat_session_id: uuid.UUID,
        user_id: str,
        role: Role,
        candidate_id: uuid.UUID,
        *,
        expected_version: int,
    ) -> LocationOutcome:
        role = _role(role)
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.get_owned(chat_session_id, user_id, for_update=True)
                stale_nearby = await repo.select_candidate(
                    row, role, candidate_id, expected_version=expected_version
                )
                if stale_nearby:
                    await AgentSteerRepository(self.session_factory).enqueue(
                        session, chat_session_id=chat_session_id,
                        event_type="location_nearby_search_stale",
                        source_key=f"agent-location-selection:{chat_session_id}:{row.version}",
                        coalesce_key="nearby-dropoff-search",
                        payload={"version": row.version},
                    )
                return _outcome(row, role)

    async def set_pin(
        self,
        chat_session_id: uuid.UUID,
        user_id: str,
        role: Role,
        lat: float,
        lng: float,
        *,
        source: PinSource,
        expected_version: int | None,
        label: str | None = None,
        gps_accuracy_m: float | None = None,
        gps_captured_at: datetime | None = None,
        reverse_lookup: bool = False,
    ) -> LocationOutcome:
        role = _role(role)
        _coords(lat, lng)
        if source not in {"gps", "manual_pin", "typed_coordinates"}:
            raise ValueError("unsupported pin source")
        if source == "gps":
            if role != "pickup":
                raise InvalidTransition("browser GPS is only supported for pickup")
            if (
                gps_accuracy_m is None or isinstance(gps_accuracy_m, bool)
                or not math.isfinite(gps_accuracy_m) or gps_accuracy_m < 0
                or gps_captured_at is None or gps_captured_at.tzinfo is None
                or gps_captured_at.utcoffset() is None
            ):
                raise ValueError("GPS requires valid accuracy and timezone-aware capture time")
        elif gps_accuracy_m is not None or gps_captured_at is not None:
            raise ValueError("GPS metadata is only valid for a GPS pin")
        if label is not None:
            label = _text(label, name="pin label", maximum=256)
        if reverse_lookup and label is None:
            async with self.session_factory() as session:
                async with session.begin():
                    repo = TripLocationRepository(session)
                    row = await repo.create_for_session(chat_session_id, user_id)
                    if expected_version is not None:
                        repo.require_version(row, expected_version)
            try:
                suggestion = await self.provider.reverse_label(lat, lng)
                label = suggestion.label if suggestion else None
            except GeoapifyError:
                pass
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.create_for_session(chat_session_id, user_id)
                await repo.set_point(
                    row, role, lat, lng, source=source, label=label,
                    expected_version=row.version if expected_version is None else expected_version,
                    gps_accuracy_m=gps_accuracy_m, gps_captured_at=gps_captured_at,
                )
                return _outcome(row, role)

    async def change_point(
        self, chat_session_id: uuid.UUID, user_id: str, role: Role,
        *, expected_version: int,
    ) -> LocationOutcome:
        role = _role(role)
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.get_owned(chat_session_id, user_id, for_update=True)
                await repo.clear_point(row, role, expected_version=expected_version)
                return _outcome(row, role)

    async def confirm_pickup_dropoff(
        self, chat_session_id: uuid.UUID, user_id: str, *, expected_version: int
    ) -> LocationOutcome:
        """UI-style confirmation; chat question binding is added in L4."""
        async with self.session_factory() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.get_owned(chat_session_id, user_id, for_update=True)
                repo.confirm_points(row, expected_version=expected_version)
                return _outcome(row, "dropoff")
