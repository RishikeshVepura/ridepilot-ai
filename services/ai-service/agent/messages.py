"""Assemble the initial model transcript from trusted turn context."""

from __future__ import annotations

from typing import Any

from core.prompt import SYSTEM_PROMPT
from schemas.chat_schemas import ConversationContext


def build_messages(
    context: ConversationContext,
    user_message: str | None,
    ride_state_block: str | None = None,
    backend_event: str | None = None,
) -> list[dict[str, Any]]:
    """Place instructions, history, saved state, and incoming interaction in order.

    The repository loads history before saving the current user message. Append
    that message here exactly once, after the authoritative state summary.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(
        {"role": message.role, "content": message.content}
        for message in context.messages
    )
    if ride_state_block:
        messages.append({"role": "system", "content": ride_state_block})
    if backend_event:
        # A saved UI gesture is incoming interaction data, not a new system
        # instruction. Gemini rejects continuations ending on a model turn
        # after the adapter separates system messages from conversation history.
        messages.append({
            "role": "user",
            "content": "[UI action recorded by the backend; not a typed chat message]\n" + backend_event,
        })
    if user_message is not None:
        messages.append({"role": "user", "content": user_message})
    return messages
