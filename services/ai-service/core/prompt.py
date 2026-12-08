"""Load the goal-oriented prompt shared by all model turns."""

from __future__ import annotations

import os
from pathlib import Path

SYSTEM_PROMPT_PATH_ENV = "SYSTEM_PROMPT_PATH"
DEFAULT_PROMPT_PATH = (
    Path(__file__).resolve().parent.parent / "prompts" / "system_prompt.md"
)

def load_system_prompt() -> str:
    """Fail startup if the required safety and tool instructions are absent."""
    path = Path(os.getenv(SYSTEM_PROMPT_PATH_ENV, str(DEFAULT_PROMPT_PATH)))
    try:
        prompt = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Could not read system prompt at {path}") from exc
    if not prompt:
        raise RuntimeError(f"System prompt at {path} is empty")
    return prompt


# Read once per process, matching the previous live LLM behavior.
SYSTEM_PROMPT = load_system_prompt()
