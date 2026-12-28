"""The agent sees the saved pickup and drop-off on every turn."""

from __future__ import annotations

import os
import unittest
import uuid

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from agent.ride_state import build_ride_state_block
from tools.context import RideTurnContext


class RideStateLocationTests(unittest.IsolatedAsyncioTestCase):
    async def test_deferred_destination_and_pickup_guidance_survive_state_reload(self) -> None:
        snapshot = {
            "version": 2, "status": "WAITING_FOR_POINTS",
            "pending_confirmation_version": None,
            "pickup": {"status": "MISSING"},
            "dropoff": {
                "status": "NEEDS_DETAIL", "query": "Olive Garden",
                "needed_detail": "pickup_required",
            },
        }
        block = await build_ride_state_block(
            RideTurnContext("rider", uuid.uuid4()), snapshot,
        )
        self.assertIn("Olive Garden", block)
        self.assertIn("Resolve pickup first", block)
        self.assertIn("Do not ask for the destination again", block)
        snapshot["pickup"] = {
            "status": "SELECTED", "lat": 33.4, "lng": -111.9,
            "label": "Saved pickup",
        }
        block = await build_ride_state_block(
            RideTurnContext("rider", uuid.uuid4()), snapshot,
        )
        self.assertIn("Pickup is already resolved", block)
        self.assertIn("Olive Garden", block)
        self.assertNotIn("Resolve pickup first", block)

    async def test_saved_query_choices_and_selected_pickup_are_reloaded(self) -> None:
        snapshot = {
            "version": 7, "status": "WAITING_FOR_POINTS",
            "pending_confirmation_version": None,
            "pickup": {"status": "SELECTED", "label": "123 Main St, Tempe, AZ"},
            "dropoff": {
                "status": "AWAITING_SELECTION", "label": None,
                "search_generation": 2, "last_presented_generation": 2,
                "last_presented_message_id": str(uuid.uuid4()),
                "candidates": [{"ordinal": 1, "label": "Olive Garden, Phoenix, AZ"}],
            },
        }
        block = await build_ride_state_block(
            RideTurnContext("rider", uuid.uuid4()), snapshot,
        )
        self.assertIn("draft version: 7", block)
        self.assertIn("123 Main St, Tempe, AZ", block)
        self.assertIn("Option 1: Olive Garden, Phoenix, AZ", block)
        self.assertNotIn("33.4", block)


if __name__ == "__main__":
    unittest.main()
