"""Model-facing tool catalog and trusted dispatch."""

from __future__ import annotations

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
    create_quote_session,
    fetch_quotes,
    select_quote,
)


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "create_quote_session",
            "description": (
                "Start a new ride search for the user. Call this once both a "
                "pickup and dropoff are known (Requirement 1.4). Pickup may be "
                "the user's current GPS location or an entered address. Provide "
                "only the address labels; the backend supplies coordinates. "
                "Never pass or guess latitude/longitude."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pickup_address": {
                        "type": "string",
                        "description": "Free-form pickup label, if given.",
                    },
                    "dropoff_address": {
                        "type": "string",
                        "description": "Free-form dropoff label, if given.",
                    },
                },
                "required": ["dropoff_address"],
            },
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
                    }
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
    "create_quote_session": create_quote_session,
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

    kwargs = dict(arguments)
    if name == "create_quote_session":
        if not arguments.get("dropoff_address"):
            raise ValueError("dropoff_address is required to start a ride search")
        if not arguments.get("pickup_address") and (
            ride_turn_context.pickup_lat is None or ride_turn_context.pickup_lng is None
        ):
            raise ValueError("a pickup address or current GPS location is required")
        kwargs.update(
            user_id=ride_turn_context.user_id,
            chat_session_id=ride_turn_context.chat_session_id,
        )
        if (
            ride_turn_context.pickup_lat is not None
            and ride_turn_context.pickup_lng is not None
        ):
            kwargs.update(
                pickup_lat=ride_turn_context.pickup_lat,
                pickup_lng=ride_turn_context.pickup_lng,
            )
    elif name in _QUOTE_ACTIONS:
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
) -> dict[str, Any]:
    """Execute a validated action and return a result envelope."""
    try:
        kwargs = validate_tool_call(name, arguments, ride_turn_context)
    except ValueError as exc:
        return _err(name, str(exc), failure_kind="invalid_request")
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
    return await TOOL_DISPATCH[name](**kwargs)
