"""FastAPI dependency providers for the AI Service.

Wires the layers together: a per-request database session and the shared chat,
LLM, and event services. The chat service opens a separate database session for
the response stream, which may outlive the request-scoped dependency.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from db.database import database
from infra.stream_publisher import stream_publisher
from services.chat_service import ChatService
from services.event_service import EventService

# Service singletons. All share the one stream publisher (and thus the one event
# bus) so events they push reach the connected SSE streams.
_chat_service = ChatService(stream_publisher, database.session_factory)
_event_service = EventService(stream_publisher)


async def get_session() -> AsyncIterator[AsyncSession]:
    """Yield a database session scoped to the request.

    Yields:
        An AsyncSession that is closed when the request finishes.
    """
    async with database.session_factory() as session:
        yield session


def get_chat_service() -> ChatService:
    """Return the service that prepares and streams chat turns."""
    return _chat_service


def get_event_service() -> EventService:
    """Return the shared internal-event service."""
    return _event_service
