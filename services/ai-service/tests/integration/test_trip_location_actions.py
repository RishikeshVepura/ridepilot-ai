"""Versioned browser actions with mocked geocoding and a disposable database."""

from __future__ import annotations

import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
os.environ.setdefault(
    "DATABASE_URL",
    TEST_DATABASE_URL or "postgresql+asyncpg://test:test@localhost/ridepilot_l3_test_placeholder",
)

from integrations.geoapify_client import GeoapifyPlace
from agent.tool_executor import ToolExecutor
from infra.event_bus import EventBus
from infra.stream_publisher import StreamPublisher
from models.chat_models import ChatSession
from models.trip_location_models import TripLocations
from repositories.trip_location_repository import StaleReplacement, StaleVersion
from schemas.trip_location_schemas import TripLocationActionRequest
from services.location_service import LocationService
from services.trip_location_action_service import TripLocationActionService
from tools.context import RideTurnContext


class FakeProvider:
    settings = SimpleNamespace(nearby_radius_m=20_000)

    async def search_places(self, name, kind, **kwargs):
        return [GeoapifyPlace(
            label="Olive Garden, Tempe, Arizona", lat=33.43, lng=-111.91,
            city="Tempe", state="Arizona", country="United States",
            result_type="place", provider_id="place-1", source="places",
        )]

    async def search_forward(self, text, **kwargs):
        return [GeoapifyPlace(
            label="123 Main St, Tempe, Arizona", lat=33.42, lng=-111.9,
            city="Tempe", state="Arizona", country="United States",
            result_type="building", provider_id="address-1", source="geocoding",
        )]

    async def resolve_cities(self, text, **kwargs):
        return []


class LocationActionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if not TEST_DATABASE_URL:
            raise unittest.SkipTest("TEST_DATABASE_URL is required")
        if not make_url(TEST_DATABASE_URL).database.startswith("ridepilot_l3_test"):
            raise unittest.SkipTest("refusing to use a non-disposable database")
        cls.engine = create_async_engine(TEST_DATABASE_URL, poolclass=pool.NullPool)
        cls.sessions = async_sessionmaker(cls.engine, expire_on_commit=False)

    async def asyncSetUp(self):
        self.actions = TripLocationActionService(self.sessions)
        self.locations = LocationService(self.sessions, FakeProvider())
        self.chat_id = await self.actions.create_session("rider")

    async def asyncTearDown(self):
        async with self.sessions() as session, session.begin():
            row = await session.get(ChatSession, self.chat_id)
            await session.delete(row)

    async def _action(self, version, body, *, action_id=None):
        request = TripLocationActionRequest.model_validate({
            "user_id": "rider", "action_id": str(action_id or uuid.uuid4()),
            "expected_version": version, "action": body,
        })
        return await self.actions.apply(self.chat_id, request)

    async def test_quote_uses_confirmed_points_and_drops_response_after_edit(self):
        pickup_lat = 33.40123456789
        pickup = await self._action(0, {
            "type": "place_pin", "role": "pickup", "lat": pickup_lat, "lng": -111.9,
        })
        dropoff = await self._action(pickup.snapshot["version"], {
            "type": "place_pin", "role": "dropoff", "lat": 33.5, "lng": -112.0,
        })
        quote_id = uuid.uuid4()
        publisher = StreamPublisher(EventBus())
        async with self.sessions() as session:
            def executor(version):
                return ToolExecutor(
                    RideTurnContext("rider", self.chat_id, location_version=version),
                    session, publisher, self.locations,
                )

            request = AsyncMock()
            with patch("tools.quote.quote_client.request", request):
                unconfirmed = await executor(dropoff.snapshot["version"])("create_quote_session", {})
                self.assertFalse(unconfirmed.result["success"])
                request.assert_not_awaited()

                confirmed = await self._action(dropoff.snapshot["version"], {
                    "type": "confirm_pickup_dropoff",
                })
                version = confirmed.snapshot["version"]

                async def edit_while_quote_is_running(*args, **kwargs):
                    await self._action(version, {
                        "type": "move_pin", "role": "pickup", "lat": 33.6, "lng": -111.9,
                    })
                    return {"id": str(quote_id)}

                request.side_effect = edit_while_quote_is_running
                result = await executor(version)("create_quote_session", {})
                self.assertFalse(result.result["success"])
                body = request.await_args.kwargs["json_body"]
                self.assertEqual(body["pickup_lat"], pickup_lat)
                self.assertEqual(body["dropoff_lat"], 33.5)
                self.assertEqual(body["source_locations_key"], f"{self.chat_id}:{version}")
        async with self.sessions() as session:
            chat = await session.get(ChatSession, self.chat_id)
            self.assertIsNone(chat.quote_session_id)

    async def test_quote_restart_requires_fresh_confirmation_after_cancel(self):
        pickup = await self._action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        dropoff = await self._action(pickup.snapshot["version"], {
            "type": "place_pin", "role": "dropoff", "lat": 33.5, "lng": -112.0,
        })
        confirmation = {"type": "confirm_pickup_dropoff"}
        confirmed = await self._action(dropoff.snapshot["version"], confirmation)
        version = confirmed.snapshot["version"]
        repeated = await self._action(version, confirmation)
        self.assertEqual(repeated.snapshot["confirmed_version"], version)
        self.assertIsNone(repeated.action["continuation_status"])
        bus = EventBus()
        events = await bus.subscribe(("rider", str(self.chat_id)))
        quote = {
            "id": str(uuid.uuid4()), "status": "CREATED",
            "pickup_lat": 33.4, "pickup_lng": -111.9,
            "dropoff_lat": 33.5, "dropoff_lng": -112.0,
        }
        with patch(
            "tools.quote.quote_client.request",
            new=AsyncMock(side_effect=[quote, {"status": "CANCELLED"},
                                       {**quote, "id": str(uuid.uuid4())}]),
        ) as request:
            async with self.sessions() as session:
                executor = ToolExecutor(
                    RideTurnContext("rider", self.chat_id, location_version=version),
                    session, StreamPublisher(bus), self.locations,
                )
                self.assertTrue((await executor("create_quote_session", {})).result["success"])
                self.assertEqual(events.get_nowait()["confirmed_version"], version)
                self.assertTrue((await executor("cancel_quote_session", {})).result["success"])
                self.assertFalse((await executor("create_quote_session", {})).result["success"])
                current = await self.locations.get_snapshot(self.chat_id, "rider")
                confirmed_again = await self._action(current["version"], confirmation)
                executor.location_version = confirmed_again.snapshot["version"]
                self.assertTrue((await executor("create_quote_session", {})).result["success"])
                await self._action(executor.location_version, {
                    "type": "move_pin", "role": "dropoff", "lat": 33.6, "lng": -112.0,
                })
                self.assertFalse(await executor._record_booking(uuid.uuid4()))
                chat = await session.get(ChatSession, self.chat_id)
                self.assertIsNone(chat.booking_id)
            self.assertNotEqual(
                request.await_args_list[0].kwargs["json_body"]["source_locations_key"],
                request.await_args_list[-1].kwargs["json_body"]["source_locations_key"],
            )

    async def test_pin_moves_compare_with_original_nearby_search_center(self):
        first = await self._action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        self.assertEqual(first.snapshot["version"], 1)
        await self.locations.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", expected_version=1,
        )
        before = await self.locations.get_snapshot(self.chat_id, "rider")
        self.assertEqual(before["dropoff"]["status"], "AWAITING_SELECTION")

        near = await self._action(before["version"], {
            "type": "move_pin", "role": "pickup", "lat": 33.402, "lng": -111.9,
        })
        self.assertIsNone(near.steer_event_id)
        self.assertEqual(near.snapshot["dropoff"]["status"], "AWAITING_SELECTION")

        far_id = uuid.uuid4()
        far_body = {
            "type": "move_pin", "role": "pickup", "lat": 33.406, "lng": -111.9,
        }
        far = await self._action(near.snapshot["version"], far_body, action_id=far_id)
        self.assertIsNotNone(far.steer_event_id)
        self.assertEqual(far.snapshot["dropoff"]["status"], "NEEDS_REFRESH")
        self.assertEqual(far.snapshot["dropoff"]["candidates"], [])
        self.assertEqual(far.action["continuation_status"], "PENDING")

        same = await self._action(near.snapshot["version"], far_body, action_id=far_id)
        self.assertFalse(same.created)
        self.assertEqual(same.action["result_version"], far.snapshot["version"])
        with self.assertRaises(StaleVersion):
            await self._action(near.snapshot["version"], {
                "type": "place_pin", "role": "dropoff", "lat": 33.5,
                "lng": -112.0,
            })

    async def test_candidate_card_selection_is_idempotent(self):
        await self._action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        outcome = await self.locations.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", expected_version=1,
        )
        selection_id = uuid.uuid4()
        body = {
            "type": "select_candidate", "role": "dropoff",
            "candidate_id": outcome.candidates[0]["candidate_id"],
        }
        selected = await self._action(outcome.version, body, action_id=selection_id)
        self.assertEqual(selected.snapshot["dropoff"]["status"], "SELECTED")
        self.assertEqual(selected.action["continuation_status"], "PENDING")
        duplicate = await self._action(outcome.version, body, action_id=selection_id)
        self.assertFalse(duplicate.created)
        self.assertEqual(duplicate.action["turn_id"], selected.action["turn_id"])

    async def test_replacement_card_preserves_quotes_until_chosen_and_rejects_old_lists(self):
        pickup = await self._action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        dropoff = await self._action(pickup.snapshot["version"], {
            "type": "place_pin", "role": "dropoff", "lat": 33.5, "lng": -112.0,
        })
        confirmed = await self._action(dropoff.snapshot["version"], {
            "type": "confirm_pickup_dropoff",
        })
        version = confirmed.snapshot["version"]
        quote_id = uuid.uuid4()
        async with self.sessions() as session, session.begin():
            chat = await session.get(ChatSession, self.chat_id)
            trip = await session.get(TripLocations, self.chat_id)
            chat.quote_session_id = trip.quote_session_id = quote_id

        for query in ("33.41, -111.91", "33.42, -111.92"):
            proposal = await self.locations.search_point(
                self.chat_id, "rider", "pickup", query,
                expected_version=version, preserve_selected=True,
            )
            body = {
                "type": "select_replacement_candidate", "role": "pickup",
                "search_id": proposal.replacement_search_id,
                "candidate_id": proposal.candidates[0]["candidate_id"],
            }
            self.assertIsNone((await self.locations.get_snapshot(
                self.chat_id, "rider"))["replacement_options"])
            with self.assertRaises(StaleReplacement):
                await self._action(version, body)
            message = await self.locations.save_agent_question(
                self.chat_id, "rider", "Which replacement?", purpose="candidate_selection",
                role="pickup", expected_version=version,
                replacement_search_id=proposal.replacement_search_id,
            )
            preview = await self.locations.get_snapshot(self.chat_id, "rider")
            self.assertEqual(preview["version"], version)
            self.assertEqual(preview["confirmed_version"], version)
            self.assertEqual(preview["pickup"]["lat"], 33.4)
            self.assertEqual(preview["replacement_options"]["message_id"], str(message))
            self.assertEqual(len(preview["replacement_options"]["candidates"]), 1)
            async with self.sessions() as session:
                self.assertEqual((await session.get(TripLocations, self.chat_id)).quote_session_id, quote_id)
            if query == "33.41, -111.91":
                old_body = body

        with self.assertRaises(StaleReplacement):
            await self._action(version, old_body)
        action_id = uuid.uuid4()
        chosen = await self._action(version, body, action_id=action_id)
        self.assertEqual(chosen.snapshot["pickup"]["lat"], 33.42)
        self.assertEqual(chosen.snapshot["dropoff"]["lat"], 33.5)
        self.assertEqual(chosen.snapshot["status"], "AWAITING_CONFIRMATION")
        self.assertEqual(chosen.snapshot["version"], version + 1)
        self.assertIsNone(chosen.snapshot["replacement_options"])
        async with self.sessions() as session:
            self.assertIsNone((await session.get(ChatSession, self.chat_id)).quote_session_id)
            self.assertIsNone((await session.get(TripLocations, self.chat_id)).quote_session_id)
        duplicated = await self._action(version, body, action_id=action_id)
        self.assertFalse(duplicated.created)
        self.assertEqual(duplicated.action["turn_id"], chosen.action["turn_id"])

    async def test_pickup_candidate_selection_invalidates_anchored_dropoff(self):
        await self._action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        dropoff = await self.locations.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", expected_version=1,
        )
        pickup = await self.locations.search_point(
            self.chat_id, "rider", "pickup", "123 Main St, Tempe",
            expected_version=dropoff.version,
        )
        selected = await self._action(pickup.version, {
            "type": "select_candidate", "role": "pickup",
            "candidate_id": pickup.candidates[0]["candidate_id"],
        })
        self.assertEqual(selected.snapshot["dropoff"]["status"], "NEEDS_REFRESH")
        self.assertEqual(selected.snapshot["dropoff"]["candidates"], [])
        self.assertIsNotNone(selected.steer_event_id)

    async def test_failed_gps_attempt_keeps_confirmed_points(self):
        pickup = await self._action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        dropoff = await self._action(pickup.snapshot["version"], {
            "type": "place_pin", "role": "dropoff", "lat": 33.5, "lng": -112.0,
        })
        confirmed = await self._action(dropoff.snapshot["version"], {
            "type": "confirm_pickup_dropoff",
        })
        failed = await self._action(confirmed.snapshot["version"], {
            "type": "gps_failed", "role": "pickup", "reason": "TIMEOUT",
        })
        self.assertEqual(failed.snapshot["status"], "CONFIRMED")
        self.assertEqual(failed.snapshot["pickup"]["lat"], 33.4)
        self.assertEqual(failed.snapshot["confirmed_version"], confirmed.snapshot["version"])
        self.assertEqual(failed.snapshot["pickup"]["error_code"], "GPS_TIMEOUT")
