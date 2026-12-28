"""Inputs and outcomes shared by the agent loop and its caller."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class TurnOutcome(str, Enum):
    """Diagnostic result of one bounded agent turn."""

    COMPLETED = "completed"
    AWAITING_INPUT = "awaiting_input"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVAL_DENIED = "approval_denied"
    TOOL_FAILED = "tool_failed"
    MODEL_FAILED = "model_failed"
    BUDGET_EXHAUSTED = "budget_exhausted"
    STEER_DEFERRED = "steer_deferred"


@dataclass(frozen=True)
class TurnInput:
    """Initial model messages prepared for one chat turn."""

    messages: list[dict[str, Any]]


@dataclass(frozen=True)
class ToolExecution:
    """Tool result plus the control signal needed by the loop."""

    result: dict[str, Any]
    awaiting_input: bool = False
    approval_event: dict[str, Any] | None = None
    input_purpose: str | None = None
    input_role: str | None = None


@dataclass(frozen=True)
class TurnResult:
    """Visible reply and diagnostic outcome produced by one loop run."""

    reply: str
    outcome: TurnOutcome
    approval_event: dict[str, Any] | None = None
    input_purpose: str | None = None
    input_role: str | None = None
