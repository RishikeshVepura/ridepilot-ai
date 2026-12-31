"""Model-facing tool catalog and trusted dispatch."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import math
import uuid
from typing import Any

from tools.context import RideTurnContext, _err
from tools.booking import (
    cancel_booking,
    confirm_booking,
    create_booking,
    get_booking_events,
    verify_booking,
)
from tools.quote import (
    cancel_quote_session,
    fetch_quotes,
    select_quote,
)


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "create_quote_session",
            "description": "Start a ride search using the saved, confirmed pickup and drop-off.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_quotes",
            "description": (
                "Fetch ride quotes from all providers in parallel for the active "
                "quote session, then summarize the cheapest and fastest options "
                "to the user (Requirements 2.1, 2.2, 2.4). The backend targets the "
                "active session automatically — take no id parameters."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "select_quote",
            "description": (
                "Record the specific quote the user chose to move toward booking "
                "(Requirement 4.1). Pass the provider and ride_type using the EXACT "
                "values listed under 'Available options' in the ride state block — "
                "copy them verbatim, do not add a provider prefix. The backend "
                "resolves the actual quote and the active session — never pass "
                "or guess any id."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "provider": {
                        "type": "string",
                        "description": (
                            "Exact provider value from the Available options list, "
                            "e.g. 'uber', 'lyft', 'waymo'."
                        ),
                    },
                    "ride_type": {
                        "type": "string",
                        "description": (
                            "Exact ride_type value from the Available options list, "
                            "e.g. 'UberX', 'Wait & Save'."
                        ),
                    },
                },
                "required": ["provider", "ride_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_quote_session",
            "description": (
                "Cancel the active ride search. "
                "The backend targets the active session automatically — takes no id."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_booking",
            "description": (
                "Create a booking session for the selected ride (Requirement 5.1). "
                "This does NOT confirm the ride; verify the final offer before "
                "the separately approved confirmation action. "
                "The backend links it to the active quote session and resolves the "
                "price, ids, and coordinates from the stored quote — pass only the "
                "provider and ride_type of the selected option. Never pass a price."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "provider": {"type": "string"},
                    "ride_type": {"type": "string"},
                },
                "required": ["provider", "ride_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify_booking",
            "description": (
                "Re-verify the final price of the active booking with the provider "
                "before confirmation (Requirements 5.2, 5.3). If the price changed, "
                "tell the user the new price and require explicit re-confirmation. "
                "The backend targets the active booking automatically — takes no id."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_location",
            "description": (
                "Search one pickup or drop-off from the rider's exact place or address text. "
                "If pickup_required is returned, resolve pickup before searching the saved drop-off. "
                "Pass a rider-stated city in stated_locality. An initial nearby drop-off search uses "
                "the selected pickup. Nearby alternatives use the selected point for that role. "
                "Use kind only for a clearly identified "
                "restaurant or shop. If unclear_venue is returned, ask for a city, address, or pin. "
                "Search again with search_location if the rider supplies a corrected name or address. "
                "A search for an already selected point keeps that point and returns replacement "
                "choices. Ask the rider to choose using request_human_input with candidate_selection "
                "and the search role. If a replacement search asks for the city, wait for the rider "
                "and use provide_location_detail with their exact answer."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "enum": ["pickup", "dropoff"]},
                    "query": {"type": "string"},
                    "stated_locality": {"type": "string"},
                    "kind": {"type": "string", "enum": ["restaurant", "shop"]},
                },
                "required": ["role", "query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "provide_location_detail",
            "description": "Resume a saved pickup or drop-off query, including a replacement search, after the rider answers its locality question. Pass the rider's exact answer; the backend retains the original address or place name. If drop-off needs pickup_required, resolve pickup instead.",
            "parameters": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "enum": ["pickup", "dropoff"]},
                    "answer": {"type": "string"},
                },
                "required": ["role", "answer"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "select_location_candidate",
            "description": "Select a numbered choice the rider just named from the currently presented pickup or drop-off list. If both lists are open and the rider did not identify which point, ask which one first.",
            "parameters": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "enum": ["pickup", "dropoff"]},
                    "option_number": {"type": "integer", "minimum": 1, "maximum": 10},
                },
                "required": ["role", "option_number"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "confirm_pickup_dropoff",
            "description": "Confirm both selected points only after the current rider message explicitly accepts the saved pickup-and-drop-off confirmation question. The backend checks that question and its version. Takes no arguments.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_human_input",
            "description": (
                "Ask the rider one specific question when their input is needed "
                "to continue. This pauses the agent turn and shows the question "
                "in chat; the rider's next message supplies the answer. This is "
                "not authorization for a protected action."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "One clear question for the rider.",
                    },
                    "purpose": {"type": "string", "enum": [
                        "location_detail", "candidate_selection",
                        "pickup_dropoff_confirmation",
                    ]},
                    "role": {"type": "string", "enum": ["pickup", "dropoff"]},
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "confirm_booking",
            "description": (
                "Confirm the active booking only after a separate, recorded "
                "human approval for the exact verified offer. The backend "
                "checks the grant and approved price ceiling. Takes no model arguments."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_booking",
            "description": (
                "Cancel the active booking with the provider (Requirement 6.4). "
                "The backend targets the active booking automatically — takes no id."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_booking_events",
            "description": (
                "Fetch the ride timeline (status milestones) for the active booking "
                "(Requirement 6.2). The backend targets the active booking "
                "automatically — takes no id."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
]

# Human input is handled by the agent executor because it pauses a turn.
TOOL_DISPATCH: dict[str, Any] = {
    "fetch_quotes": fetch_quotes,
    "select_quote": select_quote,
    "cancel_quote_session": cancel_quote_session,
    "create_booking": create_booking,
    "verify_booking": verify_booking,
    "confirm_booking": confirm_booking,
    "cancel_booking": cancel_booking,
    "get_booking_events": get_booking_events,
}

_SCHEMAS_BY_NAME = {
    schema["function"]["name"]: schema["function"]["parameters"]
    for schema in TOOL_SCHEMAS
}
for _schema in TOOL_SCHEMAS:
    _schema["function"]["parameters"]["additionalProperties"] = False

_QUOTE_ACTIONS = {"fetch_quotes", "select_quote", "cancel_quote_session"}
_BOOKING_ACTIONS = {
    "verify_booking", "confirm_booking",
    "cancel_booking", "get_booking_events",
}


def validate_tool_call(
    name: str, arguments: dict[str, Any], ride_turn_context: RideTurnContext
) -> dict[str, Any]:
    """Validate model fields and inject only server-owned identity and IDs."""
    schema = _SCHEMAS_BY_NAME.get(name)
    if schema is None:
        raise ValueError(f"unknown tool '{name}'")
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")
    arguments = dict(arguments)
    if (name == "request_human_input"
            and arguments.get("purpose") == "pickup_dropoff_confirmation"):
        # This purpose always covers the pair. A redundant role must neither
        # reject the question nor scope its downstream confirmation binding.
        arguments.pop("role", None)
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        raise ValueError(f"tool '{name}' has an invalid parameter schema")
    unknown = set(arguments) - set(properties)
    if unknown:
        raise ValueError(f"unexpected arguments: {', '.join(sorted(unknown))}")
    missing = set(schema["required"]) - set(arguments)
    if missing:
        raise ValueError(f"missing arguments: {', '.join(sorted(missing))}")
    for key, value in arguments.items():
        if properties[key]["type"] == "string" and (
            not isinstance(value, str) or not value.strip() or len(value) > 500
        ):
            raise ValueError(
                f"{key} must be a nonempty string of at most 500 characters"
            )
        if "enum" in properties[key] and value not in properties[key]["enum"]:
            raise ValueError(f"{key} has an unsupported value")
        if properties[key]["type"] == "integer" and (
            isinstance(value, bool) or not isinstance(value, int)
            or value < properties[key].get("minimum", value)
            or value > properties[key].get("maximum", value)
        ):
            raise ValueError(f"{key} must be an integer from 1 to 10")

    if name == "request_human_input":
        purpose = arguments.get("purpose")
        if purpose == "candidate_selection" and "role" not in arguments:
            raise ValueError("candidate selection questions require a role")

    kwargs = dict(arguments)
    if name in _QUOTE_ACTIONS:
        if ride_turn_context.quote_session_id is None:
            raise ValueError("there is no active quote session")
        kwargs["quote_session_id"] = ride_turn_context.quote_session_id
    elif name == "create_booking":
        if ride_turn_context.quote_session_id is None:
            raise ValueError("there is no active quote session to book")
        kwargs.update(
            user_id=ride_turn_context.user_id,
            chat_session_id=ride_turn_context.chat_session_id,
            quote_session_id=ride_turn_context.quote_session_id,
        )
    elif name in _BOOKING_ACTIONS:
        if ride_turn_context.booking_id is None:
            raise ValueError("there is no active booking")
        kwargs["booking_id"] = ride_turn_context.booking_id
    return kwargs


async def execute_tool(
    name: str, arguments: dict[str, Any], ride_turn_context: RideTurnContext,
    *, approved_price_ceiling: float | None = None,
    verification_version: uuid.UUID | str | None = None,
    quote_is_current: Callable[[], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Execute a validated action and return a result envelope."""
    try:
        kwargs = validate_tool_call(name, arguments, ride_turn_context)
    except ValueError as exc:
        return _err(name, str(exc), failure_kind="invalid_request")
    if name == "create_quote_session":
        return _err(name, "confirmed location handling requires the agent executor",
                    failure_kind="invalid_request")
    if name == "request_human_input":
        return _err(
            name, "human input requests must be handled by the agent executor",
            failure_kind="invalid_request",
        )
    if name == "confirm_booking":
        if (
            approved_price_ceiling is None
            or isinstance(approved_price_ceiling, bool)
            or not isinstance(approved_price_ceiling, (int, float))
            or not math.isfinite(approved_price_ceiling)
            or approved_price_ceiling <= 0
            or verification_version is None
        ):
            return _err(
                name, "a trusted approval grant is required before confirmation",
                failure_kind="invalid_request",
            )
        kwargs.update(
            confirmed=True,
            approved_price_ceiling=approved_price_ceiling,
            verification_version=verification_version,
        )
    if name == "create_booking" and quote_is_current is not None:
        kwargs["quote_is_current"] = quote_is_current
    return await TOOL_DISPATCH[name](**kwargs)
