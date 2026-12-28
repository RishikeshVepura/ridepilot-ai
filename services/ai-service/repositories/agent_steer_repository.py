"""Transactional storage and short-lived claims for agent steering events."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.agent_steer_models import AgentSteerEvent

MAX_PAYLOAD_BYTES = 8192
CLAIM_SECONDS = 90


@dataclass(frozen=True)
class ClaimedSteer:
    id: int
    chat_session_id: uuid.UUID
    event_type: str
    payload: dict[str, Any]
    claim_token: uuid.UUID


class SteerSourceConflict(ValueError):
    """A source key was reused for a different event."""


class AgentSteerRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def get_status(self, event_id: int) -> str | None:
        async with self.session_factory() as session:
            return await session.scalar(
                select(AgentSteerEvent.status).where(AgentSteerEvent.id == event_id)
            )

    async def supersede_pending(self, event_id: int) -> bool:
        async with self.session_factory() as session, session.begin():
            result = await session.execute(
                update(AgentSteerEvent)
                .where(AgentSteerEvent.id == event_id,
                       AgentSteerEvent.status == "PENDING")
                .values(status="SUPERSEDED")
            )
            return bool(result.rowcount)

    async def enqueue(
        self, session: AsyncSession, *, chat_session_id: uuid.UUID,
        event_type: str, source_key: str, payload: dict[str, Any],
        coalesce_key: str | None = None,
    ) -> int:
        """Join the producer's transaction; the caller commits domain state too."""
        if not event_type or len(event_type) > 64 or not source_key or len(source_key) > 128:
            raise ValueError("invalid steer event type or source key")
        if coalesce_key is not None and len(coalesce_key) > 128:
            raise ValueError("coalesce key is too long")
        try:
            encoded = json.dumps(payload, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("steer payload must be JSON data") from exc
        if not isinstance(payload, dict) or len(encoded.encode()) > MAX_PAYLOAD_BYTES:
            raise ValueError("steer payload must be a bounded JSON object")
        statement = (
            insert(AgentSteerEvent)
            .values(
                chat_session_id=chat_session_id, event_type=event_type,
                source_key=source_key, payload=payload, coalesce_key=coalesce_key,
                status="PENDING",
            )
            .on_conflict_do_nothing(constraint="uq_agent_steer_source")
            .returning(AgentSteerEvent.id)
        )
        created = (await session.execute(statement)).scalar_one_or_none()
        if created is not None:
            if coalesce_key is not None:
                # A newer unclaimed event can replace an older notification.
                # Claimed events are left alone because a turn may have read them.
                await session.execute(
                    update(AgentSteerEvent)
                    .where(
                        AgentSteerEvent.chat_session_id == chat_session_id,
                        AgentSteerEvent.event_type == event_type,
                        AgentSteerEvent.coalesce_key == coalesce_key,
                        AgentSteerEvent.status == "PENDING",
                        AgentSteerEvent.id < created,
                    )
                    .values(status="SUPERSEDED")
                )
            return created
        existing = (await session.execute(select(AgentSteerEvent).where(
            AgentSteerEvent.chat_session_id == chat_session_id,
            AgentSteerEvent.source_key == source_key,
        ))).scalar_one()
        if (existing.event_type, existing.payload, existing.coalesce_key) != (
            event_type, payload, coalesce_key,
        ):
            raise SteerSourceConflict("steer source key was reused with different data")
        return existing.id

    async def claim_next(
        self, chat_session_id: uuid.UUID, *, event_types: set[str],
        retry_expired_types: set[str],
    ) -> ClaimedSteer | None:
        if not event_types:
            return None
        now = datetime.now(timezone.utc)
        claimable = or_(
            AgentSteerEvent.status == "PENDING",
            and_(
                AgentSteerEvent.status == "CLAIMED",
                AgentSteerEvent.claim_expires_at < now,
                or_(
                    AgentSteerEvent.claim_applied.is_(False),
                    AgentSteerEvent.event_type.in_(retry_expired_types),
                ),
            ),
        )
        async with self.session_factory() as session, session.begin():
            unsafe = update(AgentSteerEvent).where(
                AgentSteerEvent.chat_session_id == chat_session_id,
                AgentSteerEvent.status == "CLAIMED",
                AgentSteerEvent.claim_expires_at < now,
                AgentSteerEvent.claim_applied.is_(True),
            )
            if retry_expired_types:
                unsafe = unsafe.where(
                    AgentSteerEvent.event_type.not_in(retry_expired_types)
                )
            await session.execute(unsafe.values(
                status="NEEDS_REVIEW", claim_token=None, claim_expires_at=None,
            ))
            row = (await session.execute(
                select(AgentSteerEvent)
                .where(
                    AgentSteerEvent.chat_session_id == chat_session_id,
                    AgentSteerEvent.event_type.in_(event_types), claimable,
                )
                .order_by(AgentSteerEvent.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )).scalar_one_or_none()
            if row is None:
                return None
            token = uuid.uuid4()
            row.status = "CLAIMED"
            row.claim_token = token
            row.claim_applied = False
            row.claim_expires_at = now + timedelta(seconds=CLAIM_SECONDS)
            return ClaimedSteer(
                row.id, row.chat_session_id, row.event_type, dict(row.payload), token,
            )

    async def mark_applied(self, event_id: int, claim_token: uuid.UUID) -> bool:
        """Persist the boundary before the model can act on this instruction."""
        async with self.session_factory() as session, session.begin():
            result = await session.execute(
                update(AgentSteerEvent)
                .where(AgentSteerEvent.id == event_id,
                       AgentSteerEvent.claim_token == claim_token,
                       AgentSteerEvent.status == "CLAIMED")
                .values(claim_applied=True)
            )
            return bool(result.rowcount)

    async def renew(self, event_id: int, claim_token: uuid.UUID) -> bool:
        async with self.session_factory() as session, session.begin():
            result = await session.execute(
                update(AgentSteerEvent)
                .where(AgentSteerEvent.id == event_id,
                       AgentSteerEvent.claim_token == claim_token,
                       AgentSteerEvent.status == "CLAIMED")
                .values(claim_expires_at=datetime.now(timezone.utc) + timedelta(seconds=CLAIM_SECONDS))
            )
            return bool(result.rowcount)

    async def complete(self, event_id: int, claim_token: uuid.UUID) -> bool:
        async with self.session_factory() as session, session.begin():
            result = await session.execute(
                update(AgentSteerEvent)
                .where(AgentSteerEvent.id == event_id,
                       AgentSteerEvent.claim_token == claim_token,
                       AgentSteerEvent.status == "CLAIMED")
                .values(status="COMPLETED", claim_token=None, claim_expires_at=None)
            )
            return bool(result.rowcount)

    async def release_or_review(
        self, event_id: int, claim_token: uuid.UUID, *, retry_safe: bool,
    ) -> bool:
        async with self.session_factory() as session, session.begin():
            result = await session.execute(
                update(AgentSteerEvent)
                .where(AgentSteerEvent.id == event_id,
                       AgentSteerEvent.claim_token == claim_token,
                       AgentSteerEvent.status == "CLAIMED")
                .values(status=case(
                    (AgentSteerEvent.claim_applied.is_(False), "PENDING"),
                    else_="PENDING" if retry_safe else "NEEDS_REVIEW",
                ),
                        claim_token=None, claim_expires_at=None)
            )
            return bool(result.rowcount)

    async def review_unsafe_expired(self, retry_expired_types: set[str]) -> int:
        """Do not replay an abandoned event unless its handler opts in."""
        async with self.session_factory() as session, session.begin():
            statement = update(AgentSteerEvent).where(
                AgentSteerEvent.status == "CLAIMED",
                AgentSteerEvent.claim_expires_at < datetime.now(timezone.utc),
                AgentSteerEvent.claim_applied.is_(True),
            )
            if retry_expired_types:
                statement = statement.where(
                    AgentSteerEvent.event_type.not_in(retry_expired_types)
                )
            result = await session.execute(statement.values(
                status="NEEDS_REVIEW", claim_token=None, claim_expires_at=None,
            ))
            return result.rowcount
