"""Stateful location workflow tests with a fake Geoapify provider.

Run against a disposable migrated PostgreSQL database named ridepilot_l3_test*.
No external API calls are made.
"""

from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import pool, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
os.environ.setdefault(
    "DATABASE_URL",
    TEST_DATABASE_URL or "postgresql+asyncpg://test:test@localhost/ridepilot_l3_test_placeholder",
)

from integrations.geoapify_client import GeoapifyCity, GeoapifyError, GeoapifyPlace
from models.chat_models import ChatMessage, ChatSession, MessageRole
from models.trip_location_models import TripLocations
from repositories.trip_location_repository import (
    InvalidTransition, SessionNotOwned, StaleVersion,
)
from services.location_service import LocationService
from agent.tool_executor import ToolExecutor
from tools.context import RideTurnContext


def place(
    label: str, city: str, *, source: str = "places", result_type: str = "place",
    name: str | None = None,
) -> GeoapifyPlace:
    return GeoapifyPlace(
        label=label, lat=33.45, lng=-112.07, city=city, state="Arizona",
        country="United States", result_type=result_type,
        provider_id=str(uuid.uuid4()), source=source, name=name,
    )


class FakeProvider:
    def __init__(self) -> None:
        self.cities: list[GeoapifyCity] = []
        self.places: list[GeoapifyPlace] = []
        self.forward: list[GeoapifyPlace] = []
        self.calls: list[tuple[str, dict]] = []
        self.error: GeoapifyError | None = None

    async def resolve_cities(self, text, **kwargs):
        self.calls.append(("cities", {"text": text, **kwargs}))
        if self.error:
            raise self.error
        return self.cities

    async def search_places(self, name, kind, **kwargs):
        self.calls.append(("places", {"name": name, "kind": kind, **kwargs}))
        if self.error:
            raise self.error
        return self.places

    async def search_forward(self, text, **kwargs):
        self.calls.append(("forward", {"text": text, **kwargs}))
        if self.error:
            raise self.error
        return self.forward

    async def reverse_label(self, lat, lng):
        self.calls.append(("reverse", {"lat": lat, "lng": lng}))
        if self.error:
            raise self.error
        return None


class LocationServiceTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if not TEST_DATABASE_URL:
            raise unittest.SkipTest("TEST_DATABASE_URL is required")
        if not make_url(TEST_DATABASE_URL).database.startswith("ridepilot_l3_test"):
            raise unittest.SkipTest("refusing to use a non-disposable database")
        cls.engine = create_async_engine(TEST_DATABASE_URL, poolclass=pool.NullPool)
        cls.sessions = async_sessionmaker(cls.engine, expire_on_commit=False)

    async def asyncSetUp(self):
        self.chat_id = uuid.uuid4()
        self.provider = FakeProvider()
        self.service = LocationService(self.sessions, self.provider)
        async with self.sessions() as session:
            async with session.begin():
                session.add(ChatSession(id=self.chat_id, user_id="rider"))

    async def asyncTearDown(self):
        async with self.sessions() as session:
            async with session.begin():
                row = await session.get(ChatSession, self.chat_id)
                await session.delete(row)

    async def _row(self):
        async with self.sessions() as session:
            return await session.get(TripLocations, self.chat_id)

    async def _rider_message(self, text: str) -> uuid.UUID:
        async with self.sessions() as session:
            async with session.begin():
                message = ChatMessage(
                    chat_session_id=self.chat_id,
                    role=MessageRole.USER.value, content=text,
                )
                session.add(message)
                await session.flush()
                return message.id

    async def _assistant_message(self, text: str) -> uuid.UUID:
        async with self.sessions() as session:
            async with session.begin():
                message = ChatMessage(
                    chat_session_id=self.chat_id,
                    role=MessageRole.ASSISTANT.value, content=text,
                )
                session.add(message)
                await session.flush()
                return message.id

    async def _save_confirmation_with_redundant_role(self, version: int):
        executor = ToolExecutor(
            RideTurnContext("rider", self.chat_id, location_version=version),
            None, AsyncMock(), self.service,
        )
        with patch("agent.tool_executor.get_client"):
            execution = await executor("request_human_input", {
                "question": "Are this pickup and drop-off correct?",
                "purpose": "pickup_dropoff_confirmation", "role": "dropoff",
            })
        self.assertTrue(execution.awaiting_input)
        self.assertIsNone(execution.input_role)
        return await self.service.save_agent_question(
            self.chat_id, "rider", execution.result["data"]["question"],
            purpose=execution.input_purpose, role=execution.input_role,
            expected_version=version,
        )

    def _city(self, name="Phoenix", state="Arizona", suffix="az"):
        return GeoapifyCity(
            label=f"{name}, {state}, United States", city=name, state=state,
            country="United States", lat=33.45, lng=-112.07,
            place_id=f"{name.lower()}-{suffix}",
        )

    async def test_saved_detail_resumes_original_name_and_kind(self):
        first = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden", kind="restaurant"
        )
        self.assertEqual(first.status, "NEEDS_DETAIL")
        row = await self._row()
        self.assertEqual(row.dropoff_query, "Olive Garden")
        self.assertEqual(row.dropoff_kind, "restaurant")
        self.assertEqual(first.needed_detail, "pickup_required")
        self.assertFalse(self.provider.calls)
        await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=first.version,
        )
        self.provider.cities = [self._city()]
        self.provider.places = [place("Olive Garden, Phoenix, AZ", "Phoenix")]
        result = await self.service.provide_detail(
            self.chat_id, "rider", "dropoff", "Phoenix, Arizona"
        )
        self.assertEqual(result.status, "AWAITING_SELECTION")
        self.assertEqual(self.provider.calls[-1][1]["name"], "Olive Garden")
        self.assertEqual(self.provider.calls[-1][1]["kind"], "restaurant")
        self.assertEqual(self.provider.calls[-1][1]["city_place_id"], "phoenix-az")
        self.assertEqual((await self._row()).dropoff_status, "AWAITING_SELECTION")
        selected = await self.service.select_candidate(
            self.chat_id, "rider", "dropoff",
            uuid.UUID(result.candidates[0]["candidate_id"]),
            expected_version=result.version,
        )
        self.assertEqual(selected.status, "SELECTED")

    async def test_nearby_search_keeps_results_across_city_lines(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="gps", expected_version=None, gps_accuracy_m=15,
            gps_captured_at=datetime.now(timezone.utc),
        )
        self.provider.places = [
            place("Olive Garden, Mesa, AZ", "Mesa"),
            place("Olive Garden, Phoenix, AZ", "Phoenix"),
        ]
        result = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", expected_version=pickup.version,
        )
        self.assertEqual(result.status, "AWAITING_SELECTION")
        self.assertEqual(len(result.candidates), 2)
        self.assertEqual(self.provider.calls[-1][1]["center"], (33.4, -111.9))
        self.assertIsNone(self.provider.calls[-1][1]["city_place_id"])
        self.assertIsNone((await self._row()).dropoff_lat)

    async def test_general_venue_uses_saved_pickup_and_keeps_plausible_choices(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        self.provider.forward = [
            place("Tempe Farmers Market, 805 S Farmer Ave", "Tempe"),
            place("2000 East Rio Salado Parkway, Tempe, AZ", "Tempe", name="Tempe Marketplace"),
            place("Tempe Market-Place, 123 Example Rd, Mesa, AZ", "Mesa"),
        ]
        result = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Tempe Market Place", expected_version=pickup.version,
        )
        self.assertEqual(self.provider.calls, [("forward", {
            "text": "Tempe Market Place", "center": (33.4, -111.9), "radius_m": 20_000,
        })])
        self.assertEqual(result.status, "AWAITING_SELECTION")
        self.assertEqual([item["label"] for item in result.candidates], [
            "2000 East Rio Salado Parkway, Tempe, AZ", "Tempe Market-Place, 123 Example Rd, Mesa, AZ",
        ])
        self.assertIsNone((await self._row()).dropoff_lat)

    async def test_general_venue_with_weak_or_empty_matches_asks_for_detail(self):
        await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        for results in ([], [place("Tempe Farmers Market, 805 S Farmer Ave", "Tempe")]):
            with self.subTest(results=results):
                self.provider.forward = results
                result = await self.service.search_point(
                    self.chat_id, "rider", "dropoff", "Tempe Marketplace",
                )
                self.assertEqual(result.status, "NEEDS_DETAIL")
                self.assertEqual(result.needed_detail, "unclear_venue")
                self.assertFalse(result.candidates)

        self.provider.cities = [self._city()]
        self.provider.forward = []
        result = await self.service.provide_detail(self.chat_id, "rider", "dropoff", "Phoenix")
        self.assertEqual(result.error_code, "NO_MATCH")
        self.assertEqual(self.provider.calls[-2:], [
            ("cities", {"text": "Phoenix"}),
            ("forward", {"text": "Tempe Marketplace", "city_place_id": "phoenix-az"}),
        ])

    async def test_general_fallback_waits_for_locality_on_address_or_unsplit_city(self):
        await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        for query in ("123 Main St", "Tempe Marketplace, Phoenix"):
            with self.subTest(query=query):
                result = await self.service.search_point(self.chat_id, "rider", "dropoff", query)
                self.assertEqual(result.needed_detail, "locality_or_pickup")
        self.assertFalse(self.provider.calls)

    async def test_pickup_move_discards_in_flight_general_venue_results(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_forward(*args, **kwargs):
            started.set()
            await release.wait()
            return [place("Tempe Marketplace, 2000 East Rio Salado Parkway", "Tempe")]

        self.provider.search_forward = slow_forward
        await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        task = asyncio.create_task(self.service.search_point(
            self.chat_id, "rider", "dropoff", "Tempe Marketplace",
        ))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            current = await self._row()
            await self.service.set_pin(
                self.chat_id, "rider", "pickup", 33.41, -111.9,
                source="manual_pin", expected_version=current.version,
            )
        finally:
            release.set()
            result = await task
        self.assertTrue(result.stale)
        self.assertEqual(result.status, "NEEDS_REFRESH")
        self.assertFalse(result.candidates)

    async def test_saved_detail_can_resume_after_pickup_is_selected(self):
        first = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden", kind="restaurant"
        )
        await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=first.version,
        )
        self.provider.places = [place("Olive Garden, Mesa, AZ", "Mesa")]
        result = await self.service.provide_detail(
            self.chat_id, "rider", "dropoff", "Use my current location."
        )
        self.assertEqual(result.status, "AWAITING_SELECTION")
        self.assertEqual(self.provider.calls[-1][1]["center"], (33.4, -111.9))

    async def test_comma_in_place_name_does_not_bypass_locality_detail(self):
        result = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden, Phoenix"
        )
        self.assertEqual(result.status, "NEEDS_DETAIL")
        self.assertEqual(result.needed_detail, "pickup_required")
        self.assertFalse(self.provider.calls)

    async def test_known_kind_with_unsplit_city_is_rejected_before_search(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        with self.assertRaisesRegex(ValueError, "separate the place name"):
            await self.service.search_point(
                self.chat_id, "rider", "dropoff", "Olive Garden, Phoenix",
                kind="restaurant", expected_version=pickup.version,
            )
        row = await self._row()
        self.assertEqual(row.version, pickup.version)
        self.assertEqual(row.dropoff_status, "MISSING")
        self.assertFalse(self.provider.calls)

    async def test_complete_address_uses_forward_even_with_place_kind(self):
        self.provider.forward = [place(
            "123 Main St, Tempe, AZ", "Tempe", source="geocoding",
            result_type="building",
        )]
        result = await self.service.search_point(
            self.chat_id, "rider", "pickup", "123 Main St, Tempe, AZ",
            kind="restaurant",
        )
        self.assertEqual(result.status, "AWAITING_SELECTION")
        self.assertEqual(self.provider.calls[-1][0], "forward")
        self.assertIsNone((await self._row()).pickup_kind)

    async def test_explicit_city_overrides_pickup_area_and_rejects_other_city(self):
        await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        self.provider.cities = [self._city()]
        self.provider.places = [
            place("Olive Garden, Phoenix, AZ", "Phoenix"),
            place("Olive Garden, Mesa, AZ", "Mesa"),
        ]
        result = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            stated_locality="Phoenix, Arizona", kind="restaurant",
        )
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(result.candidates[0]["city"], "Phoenix")
        self.assertEqual(self.provider.calls[-1][1]["city_place_id"], "phoenix-az")
        self.assertEqual(self.provider.calls[-1][1]["center"], (33.4, -111.9))

    async def test_ambiguous_city_requires_more_detail(self):
        await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        self.provider.cities = [self._city(), self._city(state="Oregon", suffix="or")]
        result = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            stated_locality="Phoenix", kind="restaurant",
        )
        self.assertEqual(result.status, "NEEDS_DETAIL")
        self.assertEqual(result.needed_detail, "ambiguous_locality")
        self.assertEqual(len(result.locality_options), 2)
        self.assertFalse(any(name == "places" for name, _ in self.provider.calls))

    async def test_destination_variants_are_saved_without_provider_calls_until_pickup(self):
        for query, kind, locality in (
            ("Olive Garden", "restaurant", None),
            ("Olive Garden", "restaurant", "Phoenix, Arizona"),
            ("123 Main St, Phoenix, AZ", None, None),
            ("33.45, -112.07", None, None),
            ("Library", None, "Phoenix, Arizona"),
        ):
            with self.subTest(query=query, locality=locality):
                result = await self.service.search_point(
                    self.chat_id, "rider", "dropoff", query,
                    kind=kind, stated_locality=locality,
                )
                self.assertEqual(result.status, "NEEDS_DETAIL")
                self.assertEqual(result.needed_detail, "pickup_required")
                self.assertFalse(result.candidates)
                self.assertFalse(self.provider.calls)
                row = await self._row()
                self.assertEqual(row.dropoff_query, query)
                self.assertEqual(row.dropoff_kind, kind)
                self.assertEqual(row.dropoff_stated_locality, locality)
                self.assertIsNone(row.dropoff_lat)

    async def test_dropoff_detail_cannot_bypass_pickup_or_overwrite_locality(self):
        first = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", stated_locality="Phoenix, Arizona",
        )
        result = await self.service.provide_detail(
            self.chat_id, "rider", "dropoff", "Tempe",
            expected_version=first.version,
        )
        self.assertEqual(result.needed_detail, "pickup_required")
        self.assertFalse(self.provider.calls)
        row = await self._row()
        self.assertEqual(row.dropoff_query, "Olive Garden")
        self.assertEqual(row.dropoff_stated_locality, "Phoenix, Arizona")
        with self.assertRaises(StaleVersion):
            await self.service.provide_detail(
                self.chat_id, "rider", "dropoff", "Mesa",
                expected_version=first.version,
            )
        self.assertEqual((await self._row()).version, result.version)

    async def test_unselected_pickup_candidates_do_not_unlock_destination_search(self):
        self.provider.forward = [place(
            "123 Main St, Tempe, AZ", "Tempe", source="geocoding",
            result_type="building",
        )]
        pickup = await self.service.search_point(
            self.chat_id, "rider", "pickup", "123 Main St, Tempe, AZ",
        )
        self.assertEqual(pickup.status, "AWAITING_SELECTION")
        self.provider.calls.clear()
        result = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", stated_locality="Phoenix, Arizona",
            expected_version=pickup.version,
        )
        self.assertEqual(result.needed_detail, "pickup_required")
        self.assertFalse(self.provider.calls)
        row = await self._row()
        self.assertEqual(row.pickup_status, "AWAITING_SELECTION")
        self.assertEqual(len(row.pickup_candidates), 1)

    async def test_selected_pickup_requires_valid_coordinates_to_unlock_search(self):
        for lat, lng in ((None, None), (91.0, -111.9)):
            with self.subTest(lat=lat, lng=lng):
                await self.service.get_snapshot(self.chat_id, "rider")
                async with self.sessions() as session, session.begin():
                    row = await session.get(TripLocations, self.chat_id)
                    row.pickup_status = "SELECTED"
                    row.pickup_lat, row.pickup_lng = lat, lng
                result = await self.service.search_point(
                    self.chat_id, "rider", "dropoff", "Olive Garden",
                    kind="restaurant", stated_locality="Phoenix, Arizona",
                )
                self.assertEqual(result.needed_detail, "pickup_required")
                self.assertFalse(self.provider.calls)

    async def test_typed_coordinates_still_select_after_pickup_is_resolved(self):
        pickup = await self.service.search_point(
            self.chat_id, "rider", "pickup", "33.4, -111.9",
        )
        self.assertEqual(pickup.status, "SELECTED")
        dropoff = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "33.45, -112.07",
            expected_version=pickup.version,
        )
        self.assertEqual(dropoff.status, "SELECTED")
        self.assertEqual((await self._row()).dropoff_lat, 33.45)
        self.assertFalse(self.provider.calls)

    async def test_old_provider_reply_cannot_replace_a_new_pin(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_places(name, kind, **kwargs):
            started.set()
            await release.wait()
            return [place("Old Olive Garden", "Mesa")]

        self.provider.search_places = slow_places
        await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        task = asyncio.create_task(self.service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden", kind="restaurant"
        ))
        await started.wait()
        current = await self._row()
        pin = await self.service.set_pin(
            self.chat_id, "rider", "dropoff", 33.5, -112.0,
            source="manual_pin", expected_version=current.version,
        )
        release.set()
        old_result = await task
        self.assertTrue(old_result.stale)
        self.assertEqual(old_result.status, "SELECTED")
        self.assertEqual((await self._row()).dropoff_lat, 33.5)
        self.assertEqual(old_result.version, pin.version)

    async def test_no_match_error_and_retry(self):
        self.provider.forward = []
        first = await self.service.search_point(
            self.chat_id, "rider", "pickup", "123 Main St, Tempe, AZ"
        )
        self.assertEqual(first.status, "LOOKUP_FAILED")
        self.assertEqual(first.error_code, "NO_MATCH")
        self.provider.error = GeoapifyError("RATE_LIMITED")
        second = await self.service.search_point(
            self.chat_id, "rider", "pickup", "123 Main St, Tempe, AZ",
            expected_version=first.version,
        )
        self.assertEqual(second.error_code, "GEOAPIFY_RATE_LIMITED")
        self.provider.error = None
        self.provider.forward = [place(
            "123 Main St, Tempe, AZ", "Tempe", source="geocoding",
            result_type="building",
        )]
        third = await self.service.search_point(
            self.chat_id, "rider", "pickup", "123 Main St, Tempe, AZ",
            expected_version=second.version,
        )
        self.assertEqual(third.status, "AWAITING_SELECTION")
        self.assertEqual(len(third.candidates), 1)

    async def test_broad_centroid_rejected(self):
        self.provider.cities = [GeoapifyCity(
            label="Tempe, Arizona, United States", city="Tempe", state="Arizona",
            country="United States", lat=33.4, lng=-111.9, place_id="tempe-az",
        )]
        self.provider.forward = [place(
            "Tempe, AZ", "Tempe", source="geocoding", result_type="city"
        )]
        result = await self.service.search_point(
            self.chat_id, "rider", "pickup", "Tempe, AZ",
            stated_locality="Tempe, Arizona",
        )
        self.assertEqual(result.error_code, "LOW_PRECISION")
        self.assertFalse(result.candidates)

    async def test_pin_edit_invalidates_confirmation_and_checks_version(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        dropoff = await self.service.set_pin(
            self.chat_id, "rider", "dropoff", 33.5, -112.0,
            source="manual_pin", expected_version=pickup.version,
        )
        confirmed = await self.service.confirm_pickup_dropoff(
            self.chat_id, "rider", expected_version=dropoff.version
        )
        self.assertEqual((await self._row()).status, "CONFIRMED")
        with self.assertRaises(StaleVersion):
            await self.service.set_pin(
                self.chat_id, "rider", "pickup", 33.41, -111.91,
                source="manual_pin", expected_version=dropoff.version,
            )
        moved = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.41, -111.91,
            source="manual_pin", expected_version=confirmed.version,
        )
        row = await self._row()
        self.assertEqual(row.pickup_lat, 33.41)
        self.assertIsNone(row.confirmed_pickup_dropoff)
        self.assertEqual(moved.status, "SELECTED")

    async def test_reverse_lookup_checks_ownership_before_provider_call(self):
        with self.assertRaises(SessionNotOwned):
            await self.service.set_pin(
                self.chat_id, "other-user", "pickup", 33.4, -111.9,
                source="manual_pin", expected_version=None, reverse_lookup=True,
            )
        self.assertFalse(self.provider.calls)

    async def test_numbered_chat_choice_requires_presented_current_generation(self):
        self.provider.forward = [place(
            "123 Main St, Tempe, AZ", "Tempe", source="geocoding",
            result_type="building",
        )]
        result = await self.service.search_point(
            self.chat_id, "rider", "pickup", "123 Main St, Tempe, AZ",
        )
        with self.assertRaises(InvalidTransition):
            await self.service.select_presented_number(
                self.chat_id, "rider", "pickup", 1,
                expected_version=result.version,
                user_message_id=uuid.uuid4(),
            )
        await self.service.save_agent_question(
            self.chat_id, "rider", "Which pickup option?",
            purpose="candidate_selection", role="pickup",
            expected_version=result.version,
        )
        answer = await self._rider_message("first one")
        selected = await self.service.select_presented_number(
            self.chat_id, "rider", "pickup", 1,
            expected_version=result.version,
            user_message_id=answer,
        )
        self.assertEqual(selected.status, "SELECTED")
        with self.assertRaises(StaleVersion):
            await self.service.select_presented_number(
                self.chat_id, "rider", "pickup", 1,
                expected_version=result.version,
                user_message_id=answer,
            )

    async def test_chat_replacement_keeps_quotes_until_rider_picks_the_saved_option(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.45, -112.07,
            source="manual_pin", expected_version=None,
        )
        dropoff = await self.service.set_pin(
            self.chat_id, "rider", "dropoff", 33.5, -112.0,
            source="manual_pin", expected_version=pickup.version,
        )
        confirmed = await self.service.confirm_pickup_dropoff(
            self.chat_id, "rider", expected_version=dropoff.version,
        )
        quote_id = uuid.uuid4()
        async with self.sessions() as session:
            async with session.begin():
                trip = await session.get(TripLocations, self.chat_id)
                chat = await session.get(ChatSession, self.chat_id)
                trip.quote_session_id = chat.quote_session_id = quote_id

        self.provider.places = [
            place("Current Coffee Shop", "Phoenix"),
            replace(place("Oak Avenue Coffee Shop", "Phoenix"), lat=33.46),
            replace(place("Central Avenue Coffee Shop", "Phoenix"), lat=33.47),
        ]
        executor = ToolExecutor(
            RideTurnContext("rider", self.chat_id, quote_session_id=quote_id,
                            location_version=confirmed.version),
            None, AsyncMock(), self.service,
        )
        with patch("agent.tool_executor.get_client"):
            search = await executor("search_location", {
                "role": "pickup", "query": "Coffee Shop", "kind": "shop",
            })
            question = await executor("request_human_input", {
                "question": "Which option?", "purpose": "candidate_selection", "role": "pickup",
            })
        self.assertEqual(search.result["data"]["options"], [
            {"number": 1, "label": "Oak Avenue Coffee Shop"},
            {"number": 2, "label": "Central Avenue Coffee Shop"},
        ])
        self.assertNotIn("replacement_search_id", search.result["data"])
        self.assertEqual(self.provider.calls[-1][1]["center"], (33.45, -112.07))
        self.assertEqual(executor.ride_turn_context.quote_session_id, quote_id)
        current = await self._row()
        self.assertEqual(current.version, confirmed.version)
        self.assertEqual(current.pickup_lat, 33.45)
        self.assertEqual(current.status, "CONFIRMED")
        self.assertEqual(current.quote_session_id, quote_id)
        self.assertEqual(current.confirmed_version, confirmed.version)
        self.assertIn("2. Central Avenue Coffee Shop", question.result["data"]["question"])
        await self.service.save_agent_question(
            self.chat_id, "rider", question.result["data"]["question"],
            purpose=question.input_purpose, role=question.input_role,
            expected_version=executor.location_version,
            replacement_search_id=executor.replacement_search_id_for_question,
        )
        message = await self._rider_message("I'll take option 2")
        with self.assertRaisesRegex(InvalidTransition, "must match"):
            await self.service.select_presented_number(
                self.chat_id, "rider", "pickup", 1,
                expected_version=confirmed.version, user_message_id=message,
            )
        updated = await self.service.select_presented_number(
            self.chat_id, "rider", "pickup", 2,
            expected_version=confirmed.version, user_message_id=message,
        )
        self.assertEqual(updated.version, confirmed.version + 1)
        self.assertEqual(updated.trip_status, "AWAITING_CONFIRMATION")
        current = await self._row()
        self.assertEqual(current.pickup_lat, 33.47)
        self.assertIsNone(current.location_replacement_options)
        self.assertIsNone(current.confirmed_version)
        self.assertIsNone(current.quote_session_id)
        async with self.sessions() as session:
            self.assertIsNone((await session.get(ChatSession, self.chat_id)).quote_session_id)
            self.assertTrue(await session.scalar(
                select(TripLocations.location_replacement_options.is_(None))
                .where(TripLocations.chat_session_id == self.chat_id)
            ))

    async def test_replacement_street_address_resumes_with_the_riders_city(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.45, -112.07,
            source="manual_pin", expected_version=None,
        )
        dropoff = await self.service.set_pin(
            self.chat_id, "rider", "dropoff", 33.5, -112.0,
            source="manual_pin", expected_version=pickup.version,
        )
        confirmed = await self.service.confirm_pickup_dropoff(
            self.chat_id, "rider", expected_version=dropoff.version,
        )
        quote_id = uuid.uuid4()
        async with self.sessions() as session:
            async with session.begin():
                trip = await session.get(TripLocations, self.chat_id)
                chat = await session.get(ChatSession, self.chat_id)
                trip.quote_session_id = chat.quote_session_id = quote_id

        request = await self._rider_message("Change my pickup to 623 W 5th St")
        context = RideTurnContext(
            "rider", self.chat_id, quote_session_id=quote_id,
            location_version=confirmed.version, user_message_id=request,
        )
        executor = ToolExecutor(context, None, AsyncMock(), self.service)
        with patch("agent.tool_executor.get_client"):
            search = await executor("search_location", {
                "role": "pickup", "query": "623 W 5th St", "kind": "shop",
            })
        self.assertTrue(search.awaiting_input)
        self.assertEqual(search.input_purpose, "location_detail")
        self.assertIn("Which city should I search for 623 W 5th St?", search.result["data"]["question"])
        pending = (await self._row()).location_replacement_options
        self.assertEqual(pending["query"], "623 W 5th St")
        self.assertIsNone(pending["kind"])
        self.assertEqual(pending["needed_detail"], "locality_or_pickup")
        self.assertEqual(pending["trip_version"], confirmed.version)
        with self.assertRaisesRegex(InvalidTransition, "rider's reply"):
            await self.service.provide_detail(
                self.chat_id, "rider", "pickup", "Tempe",
                expected_version=confirmed.version, user_message_id=request,
            )
        self.assertEqual(self.provider.calls, [])
        await self.service.save_agent_question(
            self.chat_id, "rider", search.result["data"]["question"],
            purpose=search.input_purpose, role=search.input_role,
            expected_version=confirmed.version,
            replacement_search_id=executor.replacement_search_id_for_question,
        )

        typo_reply = await self._rider_message("Tmepe")
        with self.assertRaisesRegex(InvalidTransition, "rider's reply"):
            await self.service.provide_detail(
                self.chat_id, "rider", "pickup", "Phoenix",
                expected_version=confirmed.version, user_message_id=typo_reply,
            )
        self.assertEqual(self.provider.calls, [])
        executor = ToolExecutor(
            replace(context, user_message_id=typo_reply), None, AsyncMock(), self.service,
        )
        with patch("agent.tool_executor.get_client"):
            retry = await executor("provide_location_detail", {"role": "pickup", "answer": "Tmepe"})
        self.assertTrue(retry.awaiting_input)
        self.assertEqual(retry.result["data"]["needed_detail"], "locality_not_found")
        await self.service.save_agent_question(
            self.chat_id, "rider", retry.result["data"]["question"],
            purpose=retry.input_purpose, role=retry.input_role,
            expected_version=confirmed.version,
            replacement_search_id=executor.replacement_search_id_for_question,
        )
        city_reply = await self._rider_message("Tempe")
        tempe = self._city("Tempe")
        self.provider.cities = [tempe]
        self.provider.forward = [replace(
            place("623 W 5th St, Tempe", "Tempe", source="geocoding", result_type="building"),
            lat=33.43,
        )]
        executor = ToolExecutor(
            replace(context, user_message_id=city_reply), None, AsyncMock(), self.service,
        )
        with patch("agent.tool_executor.get_client"):
            result = await executor("provide_location_detail", {"role": "pickup", "answer": "Tempe"})
            question = await executor("request_human_input", {
                "question": "Which option?", "purpose": "candidate_selection", "role": "pickup",
            })
        self.assertEqual(self.provider.calls, [
            ("cities", {"text": "Tmepe"}),
            ("cities", {"text": "Tempe"}),
            ("forward", {"text": "623 W 5th St, Tempe", "city_place_id": tempe.place_id}),
        ])
        self.assertEqual(result.result["data"]["options"], [
            {"number": 1, "label": "623 W 5th St, Tempe"},
        ])
        row = await self._row()
        self.assertEqual((row.version, row.status, row.pickup_lat, row.quote_session_id),
                         (confirmed.version, "CONFIRMED", 33.45, quote_id))
        self.assertEqual(executor.ride_turn_context.quote_session_id, quote_id)
        await self.service.save_agent_question(
            self.chat_id, "rider", question.result["data"]["question"],
            purpose=question.input_purpose, role=question.input_role,
            expected_version=confirmed.version,
            replacement_search_id=executor.replacement_search_id_for_question,
        )
        choice = await self._rider_message("Option 1")
        await self.service.select_presented_number(
            self.chat_id, "rider", "pickup", 1,
            expected_version=confirmed.version, user_message_id=choice,
        )
        row = await self._row()
        self.assertEqual((row.pickup_lat, row.dropoff_lat, row.status),
                         (33.43, 33.5, "AWAITING_CONFIRMATION"))
        self.assertIsNone(row.quote_session_id)
        self.assertIsNone(row.location_replacement_options)

    async def test_ambiguous_replacement_reply_requires_a_fresh_list_after_error(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.45, -112.07,
            source="manual_pin", expected_version=None,
        )
        self.provider.places = [replace(place("Oak Avenue Coffee Shop", "Phoenix"), lat=33.46)]
        async def present_replacements():
            result = await self.service.search_point(
                self.chat_id, "rider", "pickup", "Coffee Shop", kind="shop", preserve_selected=True,
            )
            await self.service.save_agent_question(
                self.chat_id, "rider", "Which replacement?", purpose="candidate_selection",
                role="pickup", expected_version=pickup.version,
                replacement_search_id=result.replacement_search_id,
            )

        await present_replacements()
        unclear = await self._rider_message("maybe option one")
        with self.assertRaisesRegex(InvalidTransition, "ask to see the alternatives again"):
            await self.service.select_presented_number(
                self.chat_id, "rider", "pickup", 1,
                expected_version=pickup.version, user_message_id=unclear,
            )
        await self._assistant_message("Please ask to see the alternatives again.")
        await self._rider_message("Show those alternatives again")
        await present_replacements()
        choice = await self._rider_message("option one")
        updated = await self.service.select_presented_number(
            self.chat_id, "rider", "pickup", 1,
            expected_version=pickup.version, user_message_id=choice,
        )
        self.assertEqual(updated.version, pickup.version + 1)

    async def test_replacement_search_race_and_pin_change_discard_stale_choices(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.45, -112.07,
            source="manual_pin", expected_version=None,
        )
        started, release = asyncio.Event(), asyncio.Event()

        async def search(name, kind, **kwargs):
            if name == "Old Shop":
                started.set()
                await release.wait()
            return [replace(place(name, "Phoenix"), lat=33.46)]

        with patch.object(self.provider, "search_places", side_effect=search):
            old = asyncio.create_task(self.service.search_point(
                self.chat_id, "rider", "pickup", "Old Shop", kind="shop", preserve_selected=True,
            ))
            await asyncio.wait_for(started.wait(), timeout=5)
            newer = await self.service.search_point(
                self.chat_id, "rider", "pickup", "New Shop", kind="shop", preserve_selected=True,
            )
            release.set()
            self.assertTrue((await old).stale)
        self.assertEqual(newer.version, pickup.version)
        await self.service.save_agent_question(
            self.chat_id, "rider", "Choose a replacement", purpose="candidate_selection",
            role="pickup", expected_version=pickup.version,
            replacement_search_id=newer.replacement_search_id,
        )
        edited = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.5, -112.07,
            source="manual_pin", expected_version=pickup.version,
        )
        self.assertIsNone((await self._row()).location_replacement_options)
        message = await self._rider_message("Option one")
        with self.assertRaises(InvalidTransition):
            await self.service.select_presented_number(
                self.chat_id, "rider", "pickup", 1,
                expected_version=edited.version, user_message_id=message,
            )

    async def test_failed_dropoff_replacement_preserves_selected_points(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.45, -112.07,
            source="manual_pin", expected_version=None,
        )
        dropoff = await self.service.set_pin(
            self.chat_id, "rider", "dropoff", 33.5, -112.0,
            source="manual_pin", expected_version=pickup.version,
        )
        failed = await self.service.search_point(
            self.chat_id, "rider", "dropoff", "Coffee Shop", kind="shop", preserve_selected=True,
        )
        self.assertEqual(failed.status, "LOOKUP_FAILED")
        self.assertEqual(failed.version, dropoff.version)
        self.assertEqual(self.provider.calls[-1][1]["center"], (33.5, -112.0))
        current = await self._row()
        self.assertEqual(current.dropoff_lat, 33.5)
        self.assertEqual(current.dropoff_status, "SELECTED")
        self.assertIsNone(current.location_replacement_options)

    async def test_intervening_assistant_reply_invalidates_numbered_chat_choice(self):
        self.provider.forward = [place(
            "123 Main St, Tempe, AZ", "Tempe", source="geocoding",
            result_type="building",
        )]
        result = await self.service.search_point(
            self.chat_id, "rider", "pickup", "123 Main St, Tempe, AZ",
        )
        await self.service.save_agent_question(
            self.chat_id, "rider", "Which pickup option?",
            purpose="candidate_selection", role="pickup",
            expected_version=result.version,
        )
        await self._rider_message("What about the price?")
        await self._assistant_message("We need a pickup first.")
        answer = await self._rider_message("first one")
        with self.assertRaises(InvalidTransition):
            await self.service.select_presented_number(
                self.chat_id, "rider", "pickup", 1,
                expected_version=result.version,
                user_message_id=answer,
            )

    async def test_chat_confirmation_is_bound_to_question_and_current_points(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        dropoff = await self.service.set_pin(
            self.chat_id, "rider", "dropoff", 33.5, -112.0,
            source="manual_pin", expected_version=pickup.version,
        )
        unrelated = await self._rider_message("yes")
        with self.assertRaises(InvalidTransition):
            await self.service.confirm_from_chat(
                self.chat_id, "rider", unrelated,
                expected_version=dropoff.version,
            )
        await self.service.save_agent_question(
            self.chat_id, "rider", "Confirm this pickup and drop-off?",
            purpose="pickup_dropoff_confirmation", role=None,
            expected_version=dropoff.version,
        )
        correction = await self._rider_message("yes, but change the pickup")
        with self.assertRaises(InvalidTransition):
            await self.service.confirm_from_chat(
                self.chat_id, "rider", correction,
                expected_version=dropoff.version,
            )
        acceptance = await self._rider_message("Yes")
        confirmed = await self.service.confirm_from_chat(
            self.chat_id, "rider", acceptance,
            expected_version=dropoff.version,
        )
        self.assertEqual(confirmed.trip_status, "CONFIRMED")
        self.assertIsNone((await self._row()).pending_confirmation_message_id)

    async def test_normalized_question_is_saved_and_yes_confirms_current_pair(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        dropoff = await self.service.set_pin(
            self.chat_id, "rider", "dropoff", 33.5, -112.0,
            source="manual_pin", expected_version=pickup.version,
        )
        question_id = await self._save_confirmation_with_redundant_role(dropoff.version)
        row = await self._row()
        self.assertEqual(row.pending_confirmation_message_id, question_id)
        self.assertEqual(row.pending_confirmation_version, dropoff.version)
        answer = await self._rider_message("yes")
        result = await self.service.confirm_from_chat(
            self.chat_id, "rider", answer, expected_version=dropoff.version,
        )
        self.assertEqual(result.trip_status, "CONFIRMED")
        self.assertFalse(self.provider.calls)

    async def test_normalized_question_still_requires_both_selected_points(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        with self.assertRaisesRegex(InvalidTransition, "both points must be selected"):
            await self._save_confirmation_with_redundant_role(pickup.version)
        row = await self._row()
        self.assertIsNone(row.pending_confirmation_message_id)
        self.assertIsNone(row.pending_confirmation_version)

    async def test_normalized_question_still_rejects_unrelated_reply_and_changed_version(self):
        pickup = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.4, -111.9,
            source="manual_pin", expected_version=None,
        )
        dropoff = await self.service.set_pin(
            self.chat_id, "rider", "dropoff", 33.5, -112.0,
            source="manual_pin", expected_version=pickup.version,
        )
        await self._save_confirmation_with_redundant_role(dropoff.version)
        await self._assistant_message("We should review the pickup again.")
        unrelated = await self._rider_message("yes")
        with self.assertRaises(InvalidTransition):
            await self.service.confirm_from_chat(
                self.chat_id, "rider", unrelated, expected_version=dropoff.version,
            )
        await self._save_confirmation_with_redundant_role(dropoff.version)
        answer = await self._rider_message("yes")
        moved = await self.service.set_pin(
            self.chat_id, "rider", "pickup", 33.41, -111.91,
            source="manual_pin", expected_version=dropoff.version,
        )
        with self.assertRaises(StaleVersion):
            await self.service.confirm_from_chat(
                self.chat_id, "rider", answer, expected_version=dropoff.version,
            )
        with self.assertRaises(InvalidTransition):
            await self.service.confirm_from_chat(
                self.chat_id, "rider", answer, expected_version=moved.version,
            )
        self.assertIsNone((await self._row()).confirmed_version)


if __name__ == "__main__":
    unittest.main()
