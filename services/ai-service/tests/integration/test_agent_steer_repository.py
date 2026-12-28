"""Disposable PostgreSQL checks for durable steering claims and idempotency."""

from __future__ import annotations

import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import pool, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
os.environ.setdefault(
    "DATABASE_URL",
    TEST_DATABASE_URL or "postgresql+asyncpg://test:test@localhost/ridepilot_l1_test_placeholder",
)

from models.agent_steer_models import AgentSteerEvent
from models.chat_models import ChatSession
from repositories.agent_steer_repository import AgentSteerRepository, SteerSourceConflict


class AgentSteerRepositoryTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not TEST_DATABASE_URL:
            raise unittest.SkipTest("TEST_DATABASE_URL is required")
        name = make_url(TEST_DATABASE_URL).database
        if not name.startswith(("ridepilot_l1_test", "ridepilot_l3_test")):
            raise unittest.SkipTest("refusing to use a non-disposable database")
        cls.engine = create_async_engine(TEST_DATABASE_URL, poolclass=pool.NullPool)
        cls.sessions = async_sessionmaker(cls.engine, expire_on_commit=False)
        cls.repo = AgentSteerRepository(cls.sessions)

    async def asyncSetUp(self) -> None:
        self.chat_session_id = uuid.uuid4()
        async with self.sessions() as session, session.begin():
            session.add(ChatSession(id=self.chat_session_id, user_id="rider"))

    async def asyncTearDown(self) -> None:
        async with self.sessions() as session, session.begin():
            row = await session.get(ChatSession, self.chat_session_id)
            await session.delete(row)

    async def _enqueue(self, *, source_key="action:1", payload=None) -> int:
        async with self.sessions() as session, session.begin():
            return await self.repo.enqueue(
                session, chat_session_id=self.chat_session_id,
                event_type="state_changed", source_key=source_key,
                payload=payload or {"revision": 1},
            )

    async def test_enqueue_is_atomic_idempotent_and_claim_is_exclusive(self) -> None:
        event_id = await self._enqueue()
        self.assertEqual(await self._enqueue(), event_id)
        with self.assertRaises(SteerSourceConflict):
            await self._enqueue(payload={"revision": 2})

        first = await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types={"state_changed"},
        )
        self.assertEqual(first.id, event_id)
        self.assertIsNone(await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types={"state_changed"},
        ))
        self.assertTrue(await self.repo.complete(first.id, first.claim_token))
        self.assertFalse(await self.repo.complete(first.id, first.claim_token))

    async def test_expired_claim_only_replays_when_handler_allows_it(self) -> None:
        event_id = await self._enqueue()
        first = await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types={"state_changed"},
        )
        async with self.sessions() as session, session.begin():
            await session.execute(update(AgentSteerEvent).where(
                AgentSteerEvent.id == event_id,
            ).values(claim_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        second = await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types={"state_changed"},
        )
        self.assertNotEqual(first.claim_token, second.claim_token)
        self.assertFalse(await self.repo.complete(first.id, first.claim_token))
        self.assertTrue(await self.repo.mark_applied(second.id, second.claim_token))
        await self.repo.release_or_review(second.id, second.claim_token, retry_safe=False)
        async with self.sessions() as session:
            row = (await session.execute(select(AgentSteerEvent).where(
                AgentSteerEvent.id == event_id,
            ))).scalar_one()
            self.assertEqual(row.status, "NEEDS_REVIEW")

        unsafe_id = await self._enqueue(source_key="action:unsafe")
        unsafe = await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types=set(),
        )
        self.assertEqual(unsafe.id, unsafe_id)
        self.assertTrue(await self.repo.mark_applied(unsafe.id, unsafe.claim_token))
        async with self.sessions() as session, session.begin():
            await session.execute(update(AgentSteerEvent).where(
                AgentSteerEvent.id == unsafe_id,
            ).values(claim_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        self.assertIsNone(await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types=set(),
        ))
        async with self.sessions() as session:
            row = await session.get(AgentSteerEvent, unsafe_id)
            self.assertEqual(row.status, "NEEDS_REVIEW")

    async def test_unacted_nonretryable_claim_returns_to_pending(self) -> None:
        event_id = await self._enqueue()
        first = await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types=set(),
        )
        self.assertTrue(await self.repo.release_or_review(
            first.id, first.claim_token, retry_safe=False,
        ))
        async with self.sessions() as session:
            self.assertEqual((await session.get(AgentSteerEvent, event_id)).status, "PENDING")

        second = await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types=set(),
        )
        async with self.sessions() as session, session.begin():
            await session.execute(update(AgentSteerEvent).where(
                AgentSteerEvent.id == event_id,
            ).values(claim_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        third = await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types=set(),
        )
        self.assertNotEqual(second.claim_token, third.claim_token)

    async def test_new_pending_event_supersedes_only_unclaimed_same_key(self) -> None:
        async with self.sessions() as session, session.begin():
            first_id = await self.repo.enqueue(
                session, chat_session_id=self.chat_session_id,
                event_type="state_changed", source_key="first",
                payload={"revision": 1}, coalesce_key="map",
            )
            second_id = await self.repo.enqueue(
                session, chat_session_id=self.chat_session_id,
                event_type="state_changed", source_key="second",
                payload={"revision": 2}, coalesce_key="map",
            )
        async with self.sessions() as session:
            self.assertEqual((await session.get(AgentSteerEvent, first_id)).status, "SUPERSEDED")
            self.assertEqual((await session.get(AgentSteerEvent, second_id)).status, "PENDING")

        claimed = await self.repo.claim_next(
            self.chat_session_id, event_types={"state_changed"},
            retry_expired_types={"state_changed"},
        )
        self.assertEqual(claimed.id, second_id)
        async with self.sessions() as session, session.begin():
            third_id = await self.repo.enqueue(
                session, chat_session_id=self.chat_session_id,
                event_type="state_changed", source_key="third",
                payload={"revision": 3}, coalesce_key="map",
            )
        async with self.sessions() as session:
            self.assertEqual((await session.get(AgentSteerEvent, second_id)).status, "CLAIMED")
            self.assertEqual((await session.get(AgentSteerEvent, third_id)).status, "PENDING")
