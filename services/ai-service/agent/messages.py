"""Assemble the initial model transcript from trusted turn context."""

from __future__ import annotations

from typing import Any

from core.prompt import SYSTEM_PROMPT
from schemas.chat_schemas import ConversationContext


def build_messages(
    context: ConversationContext,
    user_message: str,
    ride_state_block: str | None = None,
) -> list[dict[str, Any]]:
    """Place prompt, prior history, current ride state, and this message in order.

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
    messages.append({"role": "user", "content": user_message})
    return messages
