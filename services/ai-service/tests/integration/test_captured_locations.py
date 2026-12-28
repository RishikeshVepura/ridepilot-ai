"""Workflow tests against saved Geoapify responses, with no network transport."""
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

URL = os.getenv("TEST_DATABASE_URL")
os.environ.setdefault("DATABASE_URL", URL or "postgresql+asyncpg://test:test@localhost/unused")
from models.chat_models import ChatSession
from repositories.trip_location_repository import StaleVersion
from services.location_service import LocationService
from support.captured_geoapify import CAPTURES, replay_provider


class CapturedLocationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if not URL or not make_url(URL).database.startswith("ridepilot_l3_test"):
            self.skipTest("Disposable migrated TEST_DATABASE_URL required")
        if not CAPTURES.exists():
            self.skipTest("Local Geoapify captures required")
        self.engine = create_async_engine(URL, poolclass=pool.NullPool)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.provider, self.http = replay_provider()
        self.service = LocationService(self.sessions, self.provider)
        self.id = uuid.uuid4()
        async with self.sessions() as session, session.begin():
            session.add(ChatSession(id=self.id, user_id="captured-rider"))

    async def asyncTearDown(self):
        async with self.sessions() as session, session.begin():
            await session.delete(await session.get(ChatSession, self.id))
        await self.http.aclose()
        await self.engine.dispose()

    async def test_real_response_candidates_confirmation_and_stale_selection(self):
        # Parse the original, unbiased Places recording without changing its
        # identity. Reuse its candidates as fixtures for the pickup-first flow;
        # this does not verify a live response to the new biased HTTP request.
        cities = await self.provider.resolve_cities("Phoenix, Arizona, USA")
        place_fixtures = await self.provider.search_places(
            "Olive Garden", "restaurant", city_place_id=cities[0].place_id,
        )
        address = await self.service.search_point(
            self.id, "captured-rider", "pickup", "699 S Mill Ave, Tempe, AZ, USA",
            expected_version=0,
        )
        self.assertEqual(len(address.candidates), 3)
        pickup = await self.service.select_candidate(
            self.id, "captured-rider", "pickup", uuid.UUID(address.candidates[0]["candidate_id"]),
            expected_version=address.version,
        )
        with patch.object(self.provider, "search_places", AsyncMock(return_value=place_fixtures)) as search:
            places = await self.service.search_point(
                self.id, "captured-rider", "dropoff", "Olive Garden",
                stated_locality="Phoenix, Arizona, USA", kind="restaurant",
                expected_version=pickup.version,
            )
            search.assert_awaited_once_with(
                "Olive Garden", "restaurant", city_place_id=cities[0].place_id,
                center=(address.candidates[0]["lat"], address.candidates[0]["lng"]),
            )
        self.assertEqual(len(places.candidates), 5)
        chosen = places.candidates[1]
        selected = await self.service.select_candidate(
            self.id, "captured-rider", "dropoff", uuid.UUID(chosen["candidate_id"]),
            expected_version=places.version,
        )
        confirmed = await self.service.confirm_pickup_dropoff(
            self.id, "captured-rider", expected_version=selected.version,
        )
        snapshot = await self.service.get_snapshot(self.id, "captured-rider")
        self.assertEqual(snapshot["confirmed_pickup_dropoff"]["dropoff"]["lat"], chosen["lat"])
        self.assertEqual(snapshot["confirmed_pickup_dropoff"]["dropoff"]["lng"], chosen["lng"])
        await self.service.set_pin(
            self.id, "captured-rider", "pickup", 33.42, -111.94,
            source="manual_pin", expected_version=confirmed.version,
        )
        self.assertIsNone((await self.service.get_snapshot(self.id, "captured-rider"))["confirmed_version"])
        with self.assertRaises(StaleVersion):
            await self.service.select_candidate(
                self.id, "captured-rider", "dropoff", uuid.UUID(chosen["candidate_id"]),
                expected_version=places.version,
            )
        self.assertEqual(self.http._transport.live_calls, 0)

    async def test_reverse_label_preserves_pin_coordinates(self):
        result = await self.service.set_pin(
            self.id, "captured-rider", "pickup", 33.4233767, -111.9397847,
            source="manual_pin", expected_version=0, reverse_lookup=True,
        )
        snapshot = await self.service.get_snapshot(self.id, "captured-rider")
        self.assertIn("Taco Boy", snapshot["pickup"]["label"])
        self.assertEqual(snapshot["pickup"]["lat"], 33.4233767)
        self.assertEqual(snapshot["pickup"]["lng"], -111.9397847)
        self.assertEqual(self.http._transport.live_calls, 0)
