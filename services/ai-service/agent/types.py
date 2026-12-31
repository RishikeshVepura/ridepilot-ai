"""Inputs and outcomes shared by the agent loop and its caller."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, ClassVar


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
class RequiredHumanInput:
    """A backend-owned question the model may request but cannot replace."""

    tool_name: ClassVar[str] = "request_human_input"
    question: str
    purpose: str
    location_version: int

    @property
    def arguments(self) -> dict[str, str]:
        return {"question": self.question, "purpose": self.purpose}

    def as_next_action(self) -> dict[str, Any]:
        return {"tool": self.tool_name, "arguments": self.arguments}


@dataclass(frozen=True)
class TurnInput:
    """Initial model messages prepared for one chat turn."""

    messages: list[dict[str, Any]]
    required_human_input: RequiredHumanInput | None = None


@dataclass(frozen=True)
class ToolExecution:
    """Tool result plus the control signal needed by the loop."""

    result: dict[str, Any]
    awaiting_input: bool = False
    approval_event: dict[str, Any] | None = None
    input_purpose: str | None = None
    input_role: str | None = None
    required_human_input: RequiredHumanInput | None = None


@dataclass(frozen=True)
class TurnResult:
    """Visible reply and diagnostic outcome produced by one loop run."""

    reply: str
    outcome: TurnOutcome
    approval_event: dict[str, Any] | None = None
    input_purpose: str | None = None
    input_role: str | None = None
    question_location_version: int | None = None
