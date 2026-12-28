"""Location-specific interpretation of a durable agent steer."""

from __future__ import annotations

from dataclasses import replace

from agent.ride_state import build_ride_state_block
from agent.steering import SteerInstruction
from repositories.agent_steer_repository import ClaimedSteer


class NearbySearchStaleHandler:
    """Refresh trusted location context after a pickup-centered search expires."""

    retry_expired = False
    may_start_turn = True

    async def prepare(self, event: ClaimedSteer, executor) -> SteerInstruction:
        context = executor.ride_turn_context
        snapshot = await executor.location_service.get_snapshot(
            event.chat_session_id, context.user_id,
        )
        executor.location_version = snapshot["version"]
        executor.ride_turn_context = replace(
            context, location_version=snapshot["version"], quote_session_id=None,
        )
        state = await build_ride_state_block(executor.ride_turn_context, snapshot)
        dropoff = snapshot["dropoff"]
        if dropoff["status"] == "NEEDS_REFRESH" and dropoff["query"]:
            instruction = (
                "The saved pickup changed enough that the previous nearby "
                "drop-off choices are no longer valid. Re-run the saved drop-off "
                f"search for {dropoff['query']!r} using the current pickup. "
                "Present new candidates for the rider to choose; do not select "
                "one or confirm pickup and drop-off automatically."
            )
        else:
            instruction = (
                "The pickup or drop-off state changed. Use the latest saved "
                "state below to decide the next step."
            )
        return SteerInstruction({
            "role": "system", "content": f"{instruction}\n\n{state}",
        })
