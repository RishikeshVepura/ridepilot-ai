"""In-memory turn notification and handler delivery without external services."""

import os
import unittest
import uuid

os.environ.setdefault(
    "DATABASE_URL", "postgresql+asyncpg://test:test@localhost/ridepilot_l1_test_placeholder"
)

from agent.steering import SteerHandlers, SteerInstruction, SteerTurn, TurnSteerInbox
from repositories.agent_steer_repository import ClaimedSteer


class _Handler:
    retry_expired = True
    may_start_turn = False

    async def prepare(self, event, turn_context):
        return SteerInstruction({"role": "system", "content": f"New revision {event.payload['revision']}"})


class _Repository:
    def __init__(self, event):
        self.event = event
        self.completed = []
        self.released = []

    async def claim_next(self, session_id, *, event_types, retry_expired_types):
        event, self.event = self.event, None
        return event

    async def complete(self, event_id, token):
        self.completed.append((event_id, token))
        return True

    async def mark_applied(self, event_id, token):
        return True

    async def release_or_review(self, event_id, token, *, retry_safe):
        self.released.append((event_id, token, retry_safe))


class SteeringTests(unittest.IsolatedAsyncioTestCase):
    async def test_claimed_event_is_completed_after_persisted_turn(self):
        session_id = uuid.uuid4()
        token = uuid.uuid4()
        repo = _Repository(ClaimedSteer(1, session_id, "changed", {"revision": 3}, token))
        handlers = SteerHandlers()
        handlers.register("changed", _Handler())
        turn = SteerTurn(repo, handlers, session_id, object())

        self.assertEqual((await turn.take_steer())["content"], "New revision 3")
        await turn.mark_model_start()
        await turn.finish(persisted=True)
        self.assertEqual(repo.completed, [(1, token)])
        self.assertEqual(repo.released, [])

    async def test_unpersisted_turn_releases_only_retry_safe_claim(self):
        session_id = uuid.uuid4()
        token = uuid.uuid4()
        repo = _Repository(ClaimedSteer(2, session_id, "changed", {"revision": 4}, token))
        handlers = SteerHandlers()
        handlers.register("changed", _Handler())
        turn = SteerTurn(repo, handlers, session_id, object())

        await turn.take_steer()
        await turn.finish(persisted=False)
        self.assertEqual(repo.released, [(2, token, True)])

    async def test_notification_and_close_are_ordered(self):
        inbox = TurnSteerInbox()
        session_id = uuid.uuid4()
        signal = await inbox.register(session_id)
        delivered = await inbox.notify(session_id, 1)
        self.assertTrue(signal.is_set())
        self.assertFalse(delivered.done())
        await inbox.resolve(session_id, 1, delivered=True)
        self.assertTrue(await delivered)

        too_late = await inbox.notify(session_id, 2)
        await inbox.close(session_id, signal)
        self.assertFalse(await too_late)
        after_close = await inbox.notify(session_id, 3)
        self.assertFalse(await after_close)
