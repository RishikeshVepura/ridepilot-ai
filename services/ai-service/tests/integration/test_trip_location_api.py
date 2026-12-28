"""HTTP action and detached reply behavior with all external calls mocked."""

from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
os.environ.setdefault(
    "DATABASE_URL",
    TEST_DATABASE_URL or "postgresql+asyncpg://test:test@localhost/ridepilot_l3_test_placeholder",
)

from api.chat_routes import router as chat_router
from api.dependencies import get_chat_service, get_session
from api.trip_location_routes import router as location_router
from agent.types import TurnOutcome, TurnResult
from infra.event_bus import EventBus
from infra.stream_publisher import StreamPublisher
from integrations.geoapify_client import GeoapifyPlace
from models.chat_models import ChatSession
from services.chat_service import ChatService


class FakeProvider:
    settings = SimpleNamespace(nearby_radius_m=20_000)

    async def search_places(self, name, kind, **kwargs):
        return [GeoapifyPlace(
            label="Olive Garden, Tempe", lat=33.43, lng=-111.91,
            city="Tempe", state="Arizona", country="United States",
            result_type="place", provider_id="p1", source="places",
        )]

    async def search_forward(self, text, **kwargs):
        return []

    async def resolve_cities(self, text, **kwargs):
        return []


class FakeObservation:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def update(self, **kwargs):
        pass


class FakeLangfuse:
    def start_as_current_observation(self, **kwargs):
        return FakeObservation()


class FakeAgentLoop:
    calls = 0
    outcome = TurnOutcome.COMPLETED
    steers = []
    messages = []

    def __init__(self, settings, **kwargs):
        self.settings = SimpleNamespace(model="test", provider="mock")
        self.on_activity = kwargs["on_activity"]
        self.turn_id = kwargs["turn_id"]
        self.take_steer = kwargs["take_steer"]
        self.before_model_call = kwargs["before_model_call"]

    async def run(self, turn):
        type(self).calls += 1
        type(self).messages.append(deepcopy(turn.messages))
        instruction = await self.take_steer()
        if instruction is not None:
            type(self).steers.append(instruction["content"])
        await self.before_model_call()
        await self.on_activity({
            "type": "agent_step", "kind": "decision", "status": "completed",
            "turn_id": self.turn_id, "sequence": 1,
        })
        return TurnResult("Please review both points.", type(self).outcome)


class TripLocationApiTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if not TEST_DATABASE_URL:
            raise unittest.SkipTest("TEST_DATABASE_URL is required")
        if not make_url(TEST_DATABASE_URL).database.startswith("ridepilot_l3_test"):
            raise unittest.SkipTest("refusing to use a non-disposable database")
        cls.engine = create_async_engine(TEST_DATABASE_URL, poolclass=pool.NullPool)
        cls.sessions = async_sessionmaker(cls.engine, expire_on_commit=False)

    async def asyncSetUp(self):
        FakeAgentLoop.calls = 0
        FakeAgentLoop.outcome = TurnOutcome.COMPLETED
        FakeAgentLoop.steers = []
        FakeAgentLoop.messages = []
        self.service = ChatService(StreamPublisher(EventBus()), self.sessions)
        self.service.location_service.provider = FakeProvider()
        self.app = FastAPI()
        self.app.include_router(chat_router)
        self.app.include_router(location_router)
        self.app.dependency_overrides[get_chat_service] = lambda: self.service

        async def test_session():
            async with self.sessions() as session:
                yield session

        self.app.dependency_overrides[get_session] = test_session
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test",
        )
        self.mockers = [
            patch("services.chat_service.AgentLoop", FakeAgentLoop),
            patch("services.chat_service.get_client", return_value=FakeLangfuse()),
            patch("services.chat_service.propagate_attributes", return_value=nullcontext()),
        ]
        for mocker in self.mockers:
            mocker.start()
        response = await self.client.post("/api/chat/sessions", json={"user_id": "rider"})
        self.assertEqual(response.status_code, 200)
        self.chat_id = uuid.UUID(response.json()["chat_session_id"])

    async def asyncTearDown(self):
        if self.service._action_tasks:
            await asyncio.gather(*tuple(self.service._action_tasks))
        await self.client.aclose()
        for mocker in reversed(self.mockers):
            mocker.stop()
        async with self.sessions() as session, session.begin():
            row = await session.get(ChatSession, self.chat_id)
            await session.delete(row)

    async def _post_action(self, version, action, action_id=None):
        return await self.client.post(
            f"/api/trip-locations/{self.chat_id}/actions",
            json={
                "user_id": "rider", "action_id": str(action_id or uuid.uuid4()),
                "expected_version": version, "action": action,
            },
        )

    async def _finish_tasks(self):
        while self.service._action_tasks:
            await asyncio.gather(*tuple(self.service._action_tasks))

    async def test_session_read_ownership_and_stale_action(self):
        path = f"/api/trip-locations/{self.chat_id}"
        self.assertEqual((await self.client.get(path, params={"user_id": "rider"})).json()["version"], 0)
        self.assertEqual((await self.client.get(path, params={"user_id": "other"})).status_code, 403)
        self.assertEqual((await self.client.get(
            f"/api/trip-locations/{uuid.uuid4()}", params={"user_id": "rider"},
        )).status_code, 404)
        first = await self._post_action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        self.assertEqual(first.status_code, 200)
        stale = await self._post_action(0, {
            "type": "place_pin", "role": "dropoff", "lat": 33.5, "lng": -112.0,
        })
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["detail"]["code"], "STALE_DRAFT")
        self.assertEqual(stale.json()["detail"]["draft"]["version"], 1)

    async def test_candidate_action_streams_one_reply_without_fake_user_message(self):
        await self._post_action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        outcome = await self.service.location_service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", expected_version=1,
        )
        action_id = uuid.uuid4()
        payload = {
            "type": "select_candidate", "role": "dropoff",
            "candidate_id": outcome.candidates[0]["candidate_id"],
        }
        response = await self._post_action(outcome.version, payload, action_id)
        self.assertEqual(response.status_code, 200)
        self.assertIn('"type": "trip_locations"', response.text)
        self.assertIn('"type": "token"', response.text)
        self.assertEqual(FakeAgentLoop.calls, 1)
        self.assertEqual(FakeAgentLoop.messages[0][-1]["role"], "user")
        self.assertIn("[UI action recorded", FakeAgentLoop.messages[0][-1]["content"])
        self.assertIn("selected the dropoff candidate", FakeAgentLoop.messages[0][-1]["content"])

        duplicate = await self._post_action(outcome.version, payload, action_id)
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.json()["action"]["continuation_status"], "COMPLETED")
        self.assertEqual(FakeAgentLoop.calls, 1)
        messages = await self.client.get(
            f"/api/chat/sessions/{self.chat_id}/messages",
            params={"user_id": "rider"},
        )
        self.assertEqual([m["role"] for m in messages.json()["messages"]], ["assistant"])
        self.assertEqual(messages.json()["messages"][0]["content"], "Please review both points.")

    async def test_confirmation_action_is_incoming_turn_without_chat_confirmation_identity(self):
        pickup = await self._post_action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        dropoff = await self._post_action(pickup.json()["trip_locations"]["version"], {
            "type": "place_pin", "role": "dropoff", "lat": 33.5, "lng": -112.0,
        })
        response = await self._post_action(dropoff.json()["trip_locations"]["version"], {
            "type": "confirm_pickup_dropoff",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(FakeAgentLoop.calls, 1)
        incoming = FakeAgentLoop.messages[0][-1]
        self.assertEqual(incoming["role"], "user")
        self.assertIn("confirmed the saved pickup and drop-off", incoming["content"])
        history = await self.client.get(
            f"/api/chat/sessions/{self.chat_id}/messages", params={"user_id": "rider"},
        )
        self.assertEqual([m["role"] for m in history.json()["messages"]], ["assistant"])

    async def test_action_without_description_has_incoming_event_but_no_rider_identity(self):
        from agent.messages import build_messages

        turn = await self.service.prepare_action_turn(
            self.chat_id, "rider", backend_event=None, turn_id=uuid.uuid4(),
        )
        self.assertIsNone(turn.user_message)
        self.assertIsNone(turn.ride_turn_context.user_message)
        self.assertIsNone(turn.ride_turn_context.user_message_id)
        messages = build_messages(turn.context, turn.user_message, "Trusted ride state", turn.backend_event)
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn("[UI action recorded", messages[-1]["content"])
        self.assertIn("A saved pickup or drop-off UI action", messages[-1]["content"])
        history = await self.client.get(
            f"/api/chat/sessions/{self.chat_id}/messages", params={"user_id": "rider"},
        )
        self.assertEqual(history.json()["messages"], [])

    async def test_detached_action_finishes_without_reading_its_sse_queue(self):
        await self._post_action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        outcome = await self.service.location_service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", expected_version=1,
        )
        action_id = uuid.uuid4()
        request = {
            "user_id": "rider", "action_id": str(action_id),
            "expected_version": outcome.version,
            "action": {"type": "select_candidate", "role": "dropoff",
                       "candidate_id": outcome.candidates[0]["candidate_id"]},
        }
        from schemas.trip_location_schemas import TripLocationActionRequest
        await self.service.action_service.apply(
            self.chat_id, TripLocationActionRequest.model_validate(request),
        )
        await self.service.start_location_action_turn(self.chat_id, "rider", action_id)
        await asyncio.gather(*tuple(self.service._action_tasks))
        action = await self.service.action_service.get_action(self.chat_id, "rider", action_id)
        self.assertEqual(action["continuation_status"], "COMPLETED")
        self.assertIsNotNone(action["continuation_message_id"])

    async def test_significant_pickup_move_starts_one_steered_action_turn(self):
        await self._post_action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        outcome = await self.service.location_service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", expected_version=1,
        )
        action_id = uuid.uuid4()
        response = await self._post_action(outcome.version, {
            "type": "move_pin", "role": "pickup", "lat": 33.406, "lng": -111.9,
        }, action_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["trip_locations"]["dropoff"]["status"], "NEEDS_REFRESH")
        await self._finish_tasks()
        self.assertEqual(FakeAgentLoop.calls, 1)
        self.assertIn("Olive Garden", FakeAgentLoop.steers[0])
        self.assertEqual(FakeAgentLoop.messages[0][-1]["role"], "user")
        self.assertIn("[UI action recorded", FakeAgentLoop.messages[0][-1]["content"])
        action = await self.service.action_service.get_action(self.chat_id, "rider", action_id)
        self.assertEqual(action["continuation_status"], "COMPLETED")

    async def test_failed_continuation_resumes_only_while_draft_is_current(self):
        await self._post_action(0, {
            "type": "place_pin", "role": "pickup", "lat": 33.4, "lng": -111.9,
        })
        outcome = await self.service.location_service.search_point(
            self.chat_id, "rider", "dropoff", "Olive Garden",
            kind="restaurant", expected_version=1,
        )
        action_id = uuid.uuid4()
        FakeAgentLoop.outcome = TurnOutcome.MODEL_FAILED
        await self._post_action(outcome.version, {
            "type": "select_candidate", "role": "dropoff",
            "candidate_id": outcome.candidates[0]["candidate_id"],
        }, action_id)
        action = await self.service.action_service.get_action(self.chat_id, "rider", action_id)
        self.assertEqual(action["continuation_status"], "FAILED")
        self.assertTrue(action["continuation_retry_safe"])
        FakeAgentLoop.outcome = TurnOutcome.COMPLETED
        resumed = await self.client.post(
            f"/api/trip-locations/{self.chat_id}/actions/{action_id}/resume",
            json={"user_id": "rider"},
        )
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual(FakeAgentLoop.calls, 2)
        again = await self.client.post(
            f"/api/trip-locations/{self.chat_id}/actions/{action_id}/resume",
            json={"user_id": "rider"},
        )
        self.assertEqual(again.status_code, 409)
