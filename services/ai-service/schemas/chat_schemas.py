"""Request and response models for the AI Service chat domain.

These Pydantic models define the HTTP boundary shapes the frontend sends and
receives, plus the in-process "conversation context" bundle used when handling
a message. ORM models in models.chat_models remain the source of truth for
persisted state; these schemas are the boundary representation.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Location(BaseModel):
    """A geographic coordinate sent by the frontend (e.g. current GPS)."""

    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class ChatMessageRequest(BaseModel):
    """Request body for POST /api/chat/message.

    Mirrors the design API contract. ``chat_session_id`` is null on the user's
    first message; the AI Service creates a session and returns its id in the
    first SSE event. ``location`` is optional and carries the user's current
    coordinates when they choose to use their current location as pickup.
    """

    user_id: str = Field(min_length=1)
    chat_session_id: uuid.UUID | None = None
    # Bound user-controlled prompt size before it is stored and replayed into
    # later model turns. This is a cost/quota guardrail as well as input hygiene.
    message: str = Field(min_length=1, max_length=2_000)
    location: Location | None = None

    @field_validator("user_id")
    @classmethod
    def normalize_user_id(cls, value: str) -> str:
        """Store one canonical ID and reject whitespace-only identities."""
        user_id = value.strip()
        if not user_id:
            raise ValueError("user_id must not be blank")
        return user_id

    @field_validator("message")
    @classmethod
    def require_message_text(cls, value: str) -> str:
        """Reject blank turns without changing the text sent to the model."""
        if not value.strip():
            raise ValueError("message must not be blank")
        return value


class ChatMessageOut(BaseModel):
    """A single stored chat message as returned to the caller."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    chat_session_id: uuid.UUID
    role: str
    content: str
    created_at: datetime


class ChatSessionOut(BaseModel):
    """A chat session as returned to the caller."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: str
    status: str
    quote_session_id: uuid.UUID | None = None
    booking_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime


class ConversationContext(BaseModel):
    """The context window loaded per request to drive a chat turn.

    Bundles the recent conversation history (last N stored messages, oldest
    first) with the current chat-linked ride state (quote session and booking
    ids). This is the bounded state replayed into a turn; authoritative quote
    and booking details still come from tools. Returned by
    ChatRepository.load_context.
    """

    chat_session_id: uuid.UUID
    user_id: str
    status: str
    quote_session_id: uuid.UUID | None = None
    booking_id: uuid.UUID | None = None
    messages: list[ChatMessageOut] = Field(default_factory=list)
