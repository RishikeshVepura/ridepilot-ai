"""Semantic agent tools over the saved pickup and drop-off workflow."""

from __future__ import annotations

import re
from textwrap import shorten
from typing import Any

from agent.types import RequiredHumanInput
from repositories.trip_location_repository import (
    InvalidTransition, StaleVersion, TripLocationError,
)
from services.location_service import LocationOutcome, LocationService
from tools.context import RideTurnContext, _err

LOCATION_TOOL_NAMES = frozenset({
    "search_location", "provide_location_detail",
    "select_location_candidate", "confirm_pickup_dropoff",
})
PICKUP_ROLE = re.compile(r"\b(?:pickup|pick[ -]?up|origin|starting point)\b", re.I)
DROPOFF_ROLE = re.compile(r"\b(?:dropoff|drop[ -]?off|destination)\b", re.I)


def required_trip_confirmation(snapshot: dict[str, Any]) -> RequiredHumanInput | None:
    if snapshot.get("status") != "AWAITING_CONFIRMATION":
        return None
    pickup = shorten(snapshot["pickup"]["label"], width=200, placeholder="…")
    dropoff = shorten(snapshot["dropoff"]["label"], width=200, placeholder="…")
    return RequiredHumanInput(
        question=f"Pickup: {pickup}. Drop-off: {dropoff}. Are both locations correct?",
        purpose="pickup_dropoff_confirmation",
        location_version=snapshot["version"],
    )


def compact_search_location_result(result: dict[str, Any]) -> dict[str, Any]:
    """Strip model-irrelevant fields without mutating the diagnostic result."""
    compact = {key: value for key, value in result.items()
               if key != "tool" and value is not None}
    data = result.get("data")
    if not isinstance(data, dict):
        return compact
    if (result.get("success") and data.get("point_status") == "NEEDS_DETAIL"
            and data.get("needed_detail") == "pickup_required"):
        compact["data"] = {
            key: data[key] for key in ("needed_detail", "next_question")
            if data.get(key) is not None
        }
    else:
        compact["data"] = {
            key: value for key, value in data.items()
            if key not in {"draft_version", "replacement_search_id"}
            and value is not None and value != []
            and not (key == "trip_status" and value == "WAITING_FOR_POINTS")
        }
    return compact


def _result(name: str, outcome: LocationOutcome, snapshot: dict[str, Any]) -> dict[str, Any]:
    if outcome.stale:
        return _err(name, "pickup or drop-off changed during this search; review the latest points", failure_kind="business")
    point = snapshot[outcome.role]
    options = [
        {"number": item["ordinal"], "label": item["label"]}
        for item in outcome.candidates
    ]
    pickup_required = outcome.status == "NEEDS_DETAIL" and outcome.needed_detail == "pickup_required"
    nearby_label = (
        "the current drop-off"
        if outcome.role == "dropoff" and outcome.replacement_search_id is not None
        else "the current pickup"
    )
    pin_label = "pickup pin" if outcome.role == "pickup" else "drop-off pin"
    question = (
        "Where are you starting from? Use your current location or enter a pickup address."
        if pickup_required else
        "Which numbered option do you mean?" if outcome.status == "AWAITING_SELECTION"
        else f"I couldn't find a clear match near {nearby_label}. "
        f"What city or street address should I search? You can also place a {pin_label}."
        if outcome.needed_detail == "unclear_venue"
        else "Which city or area should I search, or should I use your pickup area?"
        if outcome.status == "NEEDS_DETAIL"
        else "Can you give a more precise address, place, or pin?"
        if outcome.status == "LOOKUP_FAILED" else None
    )
    if outcome.replacement_detail_query is not None:
        role_label = "pickup" if outcome.role == "pickup" else "drop-off"
        question = (
            f"Which city should I search for {outcome.replacement_detail_query}? "
            f"Your current {role_label} is still selected."
        )
        if outcome.locality_options:
            question += " I found these cities: " + "; ".join(outcome.locality_options) + "."
    return {
        "success": True,
        "tool": name,
        "data": {
            "role": outcome.role,
            "point_status": outcome.status,
            "trip_status": outcome.trip_status,
            "draft_version": outcome.version,
            "options": options,
            "selected_label": point.get("label") if outcome.status == "SELECTED" else None,
            "needed_detail": outcome.needed_detail,
            "locality_options": list(outcome.locality_options),
            "error_code": outcome.error_code,
            "next_question": question,
            **({
                "replacement_search_id": outcome.replacement_search_id,
                "kept_current_location": True,
            } if outcome.replacement_search_id is not None else {}),
            **({"next_step": "await_replacement_city"}
               if outcome.replacement_detail_query is not None else {}),
            **({"next_step": "resolve_pickup", "next_role": "pickup"} if pickup_required else {}),
        },
    }


async def run_location_tool(
    name: str, arguments: dict[str, Any], context: RideTurnContext,
    service: LocationService, *, expected_version: int,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Return a model-safe result and the full UI snapshot after a mutation."""
    try:
        if name == "search_location":
            outcome = await service.search_point(
                context.chat_session_id, context.user_id,
                arguments["role"], arguments["query"],
                stated_locality=arguments.get("stated_locality"),
                kind=arguments.get("kind"), expected_version=expected_version,
                preserve_selected=True,
            )
        elif name == "provide_location_detail":
            outcome = await service.provide_detail(
                context.chat_session_id, context.user_id,
                arguments["role"], arguments["answer"],
                expected_version=expected_version,
                user_message_id=context.user_message_id,
            )
        elif name == "select_location_candidate":
            if context.user_message_id is None:
                raise InvalidTransition("a rider reply is required for a numbered chat choice")
            snapshot = await service.get_snapshot(context.chat_session_id, context.user_id)
            if snapshot["version"] != expected_version:
                raise StaleVersion(snapshot["version"])
            if (
                snapshot["pickup"]["status"] == "AWAITING_SELECTION"
                and snapshot["dropoff"]["status"] == "AWAITING_SELECTION"
            ):
                rider_text = context.user_message or ""
                stated_roles = {
                    role for role, pattern in (
                        ("pickup", PICKUP_ROLE), ("dropoff", DROPOFF_ROLE)
                    ) if pattern.search(rider_text)
                }
                if stated_roles != {arguments["role"]}:
                    raise InvalidTransition(
                        "say whether your numbered choice is for pickup or drop-off"
                    )
            outcome = await service.select_presented_number(
                context.chat_session_id, context.user_id,
                arguments["role"], arguments["option_number"],
                expected_version=expected_version,
                user_message_id=context.user_message_id,
            )
        elif name == "confirm_pickup_dropoff":
            if context.user_message_id is None:
                raise InvalidTransition("a rider reply is required for chat confirmation")
            outcome = await service.confirm_from_chat(
                context.chat_session_id, context.user_id,
                context.user_message_id, expected_version=expected_version,
            )
        else:
            return _err(name, "unknown location tool", failure_kind="invalid_request"), None
        snapshot = await service.get_snapshot(context.chat_session_id, context.user_id)
        if snapshot["version"] != outcome.version:
            raise StaleVersion(snapshot["version"])
        return _result(name, outcome, snapshot), snapshot
    except StaleVersion as exc:
        return _err(name, f"pickup and drop-off changed to version {exc.current_version}; review them before retrying", failure_kind="business"), None
    except (InvalidTransition, TripLocationError, ValueError) as exc:
        return _err(name, str(exc), failure_kind="business"), None
