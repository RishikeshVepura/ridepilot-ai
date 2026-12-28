"""Safe, rider-facing labels for live agent activity."""

TOOL_LABELS = {
    "search_location": "Looking up the location",
    "provide_location_detail": "Refining the location search",
    "select_location_candidate": "Selecting the location",
    "confirm_pickup_dropoff": "Confirming pickup and drop-off",
    "create_quote_session": "Starting your ride search",
    "fetch_quotes": "Checking ride options",
    "select_quote": "Selecting your ride",
    "cancel_quote_session": "Cancelling your ride search",
    "create_booking": "Preparing your booking",
    "verify_booking": "Verifying the final price",
    "request_human_input": "Waiting for your answer",
    "confirm_booking": "Preparing booking approval",
    "cancel_booking": "Cancelling your booking",
    "get_booking_events": "Checking ride updates",
}


def tool_label(name: str) -> str:
    """Return a safe label even if the model requests an unknown tool."""
    return TOOL_LABELS.get(name, "Checking an action")
