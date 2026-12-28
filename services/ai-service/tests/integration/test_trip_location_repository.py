"""PostgreSQL tests for versioned pickup/drop-off persistence.

Run with TEST_DATABASE_URL pointing at a disposable database named
``ridepilot_l1_test*`` or ``ridepilot_l3_test*``. Apply the AI Service
Alembic migrations first.
No external APIs are used.
"""

from __future__ import annotations

import os
import asyncio
import unittest
import uuid

from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
os.environ.setdefault(
    "DATABASE_URL",
    TEST_DATABASE_URL or "postgresql+asyncpg://test:test@localhost/ridepilot_l1_test_placeholder",
)

from models.chat_models import ChatSession
from repositories.trip_location_repository import (
    ActionConflict,
    InvalidTransition,
    SessionNotOwned,
    StaleVersion,
    TripLocationRepository,
)


class TripLocationRepositoryTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not TEST_DATABASE_URL:
            raise unittest.SkipTest("TEST_DATABASE_URL is required")
        database_name = make_url(TEST_DATABASE_URL).database
        if not database_name.startswith(("ridepilot_l1_test", "ridepilot_l3_test")):
            raise unittest.SkipTest("refusing to use a non-disposable database")
        # IsolatedAsyncioTestCase uses a new event loop per test. Avoid pooling
        # asyncpg connections across those loops.
        cls.engine = create_async_engine(TEST_DATABASE_URL, poolclass=pool.NullPool)
        cls.sessions = async_sessionmaker(cls.engine, expire_on_commit=False)

    @classmethod
    def tearDownClass(cls) -> None:
        # Async disposal is done by the test runner process after test methods.
        pass

    async def asyncSetUp(self) -> None:
        self.chat_session_id = uuid.uuid4()
        async with self.sessions() as session:
            async with session.begin():
                session.add(ChatSession(id=self.chat_session_id, user_id="rider"))

    async def asyncTearDown(self) -> None:
        async with self.sessions() as session:
            async with session.begin():
                row = await session.get(ChatSession, self.chat_session_id)
                await session.delete(row)

    async def test_ownership_and_version_zero(self) -> None:
        async with self.sessions() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                with self.assertRaises(SessionNotOwned):
                    await repo.create_for_session(self.chat_session_id, "someone-else")
                row = await repo.create_for_session(self.chat_session_id, "rider")
                self.assertEqual(row.version, 0)
                self.assertEqual(row.pickup_status, "MISSING")
                self.assertEqual(row.dropoff_status, "MISSING")
                again = await repo.create_for_session(self.chat_session_id, "rider")
                self.assertEqual(again.chat_session_id, row.chat_session_id)

    async def test_point_edit_invalidates_confirmation_and_quote(self) -> None:
        async with self.sessions() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.create_for_session(self.chat_session_id, "rider")
                await repo.set_point(
                    row, "pickup", 33.4, -111.9, source="gps", label="Pickup",
                    expected_version=0, gps_accuracy_m=12,
                )
                await repo.set_point(
                    row, "dropoff", 33.5, -112.0, source="manual_pin",
                    label="Drop-off", expected_version=1,
                )
                self.assertEqual(row.status, "AWAITING_CONFIRMATION")
                repo.confirm_points(row, expected_version=2)
                self.assertEqual(row.confirmed_version, 3)
                self.assertEqual(row.confirmed_pickup_dropoff["pickup"]["lat"], 33.4)
                row.quote_session_id = uuid.uuid4()
                chat = await session.get(ChatSession, self.chat_session_id)
                chat.quote_session_id = row.quote_session_id

        async with self.sessions() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.get_owned(self.chat_session_id, "rider", for_update=True)
                with self.assertRaises(StaleVersion):
                    await repo.set_point(
                        row, "pickup", 33.41, -111.91, source="manual_pin",
                        expected_version=2,
                    )
                await repo.set_point(
                    row, "pickup", 33.41, -111.91, source="manual_pin",
                    expected_version=3,
                )
                self.assertEqual(row.version, 4)
                self.assertIsNone(row.confirmed_pickup_dropoff)
                self.assertIsNone(row.confirmed_version)
                self.assertIsNone(row.quote_session_id)
                self.assertEqual(row.status, "AWAITING_CONFIRMATION")
                self.assertIsNone((await session.get(ChatSession, self.chat_session_id)).quote_session_id)

    async def test_old_search_generation_cannot_replace_or_select(self) -> None:
        candidate_id = uuid.uuid4()
        async with self.sessions() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.create_for_session(self.chat_session_id, "rider")
                old = await repo.begin_search(row, "dropoff", "Olive Garden")
                current = await repo.begin_search(row, "dropoff", "Olive Garden Phoenix")
                self.assertFalse(repo.save_candidates(row, "dropoff", old, []))
                self.assertEqual(row.dropoff_status, "SEARCHING")
                self.assertTrue(repo.save_candidates(row, "dropoff", current, [{
                    "candidate_id": str(candidate_id), "generation": current,
                    "ordinal": 1, "label": "Olive Garden, Phoenix",
                    "lat": 33.45, "lng": -112.07, "source": "places",
                }]))
                self.assertEqual(row.dropoff_status, "AWAITING_SELECTION")
                with self.assertRaises(InvalidTransition):
                    await repo.select_candidate(
                        row, "dropoff", uuid.uuid4(), expected_version=row.version
                    )
                await repo.select_candidate(
                    row, "dropoff", candidate_id, expected_version=row.version
                )
                self.assertEqual(row.dropoff_label, "Olive Garden, Phoenix")
                self.assertEqual(row.dropoff_status, "SELECTED")

    async def test_action_idempotency_and_conflicting_reuse(self) -> None:
        action_id = uuid.uuid4()
        async with self.sessions() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.create_for_session(self.chat_session_id, "rider")
                action, created = await repo.get_or_create_action(
                    row.chat_session_id, action_id, "move_pin",
                    {"role": "pickup", "lat": 33.4, "lng": -111.9}, 0,
                )
                self.assertTrue(created)
                action.result_version = 1

        async with self.sessions() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                await repo.get_owned(self.chat_session_id, "rider", for_update=True)
                same, created = await repo.get_or_create_action(
                    self.chat_session_id, action_id, "move_pin",
                    {"role": "pickup", "lat": 33.4, "lng": -111.9}, 0,
                )
                self.assertFalse(created)
                self.assertEqual(same.result_version, 1)
                with self.assertRaises(ActionConflict):
                    await repo.get_or_create_action(
                        self.chat_session_id, action_id, "move_pin",
                        {"role": "pickup", "lat": 33.5, "lng": -111.9}, 0,
                    )

    async def test_same_session_mutations_use_chat_then_trip_lock_order(self) -> None:
        async with self.sessions() as session:
            async with session.begin():
                await TripLocationRepository(session).create_for_session(
                    self.chat_session_id, "rider"
                )

        competitor_started = asyncio.Event()

        async def competing_creation() -> int:
            async with self.sessions() as session:
                async with session.begin():
                    competitor_started.set()
                    row = await TripLocationRepository(session).create_for_session(
                        self.chat_session_id, "rider"
                    )
                    return row.version

        async with self.sessions() as session:
            async with session.begin():
                repo = TripLocationRepository(session)
                row = await repo.get_owned(
                    self.chat_session_id, "rider", for_update=True
                )
                competing_task = asyncio.create_task(competing_creation())
                await competitor_started.wait()
                await asyncio.sleep(0.1)
                await repo.set_point(
                    row, "pickup", 33.4, -111.9,
                    source="manual_pin", expected_version=0,
                )

        self.assertEqual(await asyncio.wait_for(competing_task, timeout=3), 1)


if __name__ == "__main__":
    unittest.main()
