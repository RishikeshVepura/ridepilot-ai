"""Typed steer handlers and process-local notifications for active turns."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from repositories.agent_steer_repository import AgentSteerRepository, ClaimedSteer


@dataclass(frozen=True)
class SteerInstruction:
    """A trusted instruction assembled from current backend state."""

    trusted_message: dict[str, str]


class SteerHandler(Protocol):
    """Domain-owned preparation and replay policy for one event type."""

    retry_expired: bool
    may_start_turn: bool

    async def prepare(self, event: ClaimedSteer, turn_context: Any) -> SteerInstruction:
        ...


class SteerHandlers:
    def __init__(self) -> None:
        self._handlers: dict[str, SteerHandler] = {}

    def register(self, event_type: str, handler: SteerHandler) -> None:
        if not event_type or event_type in self._handlers:
            raise ValueError("steer event type must be unique and nonempty")
        self._handlers[event_type] = handler

    def get(self, event_type: str) -> SteerHandler:
        return self._handlers[event_type]

    @property
    def event_types(self) -> set[str]:
        return set(self._handlers)

    @property
    def retry_expired_types(self) -> set[str]:
        return {name for name, handler in self._handlers.items() if handler.retry_expired}


class TurnSteerInbox:
    """Track whether a committed event was actually handled by a live turn."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._active: dict[uuid.UUID, set[asyncio.Event]] = {}
        self._receipts: dict[uuid.UUID, dict[int, list[asyncio.Future[bool]]]] = {}

    async def register(self, chat_session_id: uuid.UUID) -> asyncio.Event:
        signal = asyncio.Event()
        async with self._lock:
            self._active.setdefault(chat_session_id, set()).add(signal)
        return signal

    async def notify(
        self, chat_session_id: uuid.UUID, event_id: int,
    ) -> asyncio.Future[bool]:
        """Return a receipt resolved after persistence or when all turns close.

        A live listener is only a possibility of delivery, not an acceptance.
        The producer must check the event row before starting any fallback turn.
        """
        receipt = asyncio.get_running_loop().create_future()
        async with self._lock:
            listeners = self._active.get(chat_session_id, set())
            for signal in listeners:
                signal.set()
            if listeners:
                self._receipts.setdefault(chat_session_id, {}).setdefault(
                    event_id, [],
                ).append(receipt)
            else:
                receipt.set_result(False)
        return receipt

    async def resolve(
        self, chat_session_id: uuid.UUID, event_id: int, *, delivered: bool,
    ) -> None:
        async with self._lock:
            session_receipts = self._receipts.get(chat_session_id, {})
            receipts = session_receipts.pop(event_id, [])
            if not session_receipts:
                self._receipts.pop(chat_session_id, None)
            for receipt in receipts:
                if not receipt.done():
                    receipt.set_result(delivered)

    async def close(self, chat_session_id: uuid.UUID, signal: asyncio.Event) -> None:
        async with self._lock:
            listeners = self._active.get(chat_session_id)
            if listeners is not None:
                listeners.discard(signal)
                if not listeners:
                    self._active.pop(chat_session_id, None)
                    pending = self._receipts.pop(chat_session_id, {})
                    for receipts in pending.values():
                        for receipt in receipts:
                            if not receipt.done():
                                receipt.set_result(False)


class SteerTurn:
    """Claim and prepare events for one running agent turn."""

    def __init__(
        self, repository: AgentSteerRepository, handlers: SteerHandlers,
        chat_session_id: uuid.UUID, turn_context: Any,
    ) -> None:
        self.repository = repository
        self.handlers = handlers
        self.chat_session_id = chat_session_id
        self.turn_context = turn_context
        self.claims: list[tuple[ClaimedSteer, bool]] = []
        self._applied_ids: set[int] = set()
        self._lost_claim = False

    async def take_steer(self) -> dict[str, str] | None:
        if self._lost_claim:
            raise RuntimeError("agent steer claim was lost")
        event = await self.repository.claim_next(
            self.chat_session_id,
            event_types=self.handlers.event_types,
            retry_expired_types=self.handlers.retry_expired_types,
        )
        if event is None:
            return None
        handler = self.handlers.get(event.event_type)
        try:
            instruction = await handler.prepare(event, self.turn_context)
            if (instruction.trusted_message.get("role") != "system"
                    or not instruction.trusted_message.get("content")):
                raise ValueError("steer handler must return a nonempty system message")
        except Exception:
            await self.repository.release_or_review(
                event.id, event.claim_token, retry_safe=handler.retry_expired,
            )
            raise
        self.claims.append((event, handler.retry_expired))
        return instruction.trusted_message

    async def mark_model_start(self) -> None:
        """Persist which claimed instructions may influence a model decision."""
        if self._lost_claim:
            raise RuntimeError("agent steer claim was lost")
        for event, _ in self.claims:
            if event.id not in self._applied_ids:
                if not await self.repository.mark_applied(event.id, event.claim_token):
                    self._lost_claim = True
                    raise RuntimeError("agent steer claim was lost")
                self._applied_ids.add(event.id)

    async def renew_claims(self) -> None:
        for event, _ in self.claims:
            if not await self.repository.renew(event.id, event.claim_token):
                self._lost_claim = True
                raise RuntimeError("agent steer claim was lost")

    async def finish(self, *, persisted: bool) -> dict[int, bool]:
        outcomes: dict[int, bool] = {}
        for event, retry_safe in self.claims:
            if persisted:
                outcomes[event.id] = bool(await self.repository.complete(
                    event.id, event.claim_token,
                ))
            else:
                await self.repository.release_or_review(
                    event.id, event.claim_token, retry_safe=retry_safe,
                )
                outcomes[event.id] = False
        self.claims.clear()
        self._applied_ids.clear()
        return outcomes


async def keep_claims_alive(
    turn: SteerTurn, *, interval_seconds: float = 30,
) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        await turn.renew_claims()
