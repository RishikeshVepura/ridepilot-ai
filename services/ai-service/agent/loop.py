"""Bounded model decision loop with complete tool transcripts."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import Any

from agent.activity import tool_label
from agent.types import RequiredHumanInput, ToolExecution, TurnInput, TurnOutcome, TurnResult
from core.llm_config import (
    MAX_TOOL_CALLS_PER_ROUND,
    MAX_TOOL_RESULT_CHARS,
    MAX_TOOL_ROUNDS,
    LLMSettings,
)
from services.llm_client import create_llm_stream

logger = logging.getLogger("ai-service.agent")
MODEL_ERROR_REPLY = "Sorry, I couldn't generate a response. Please try again."
TOOL_ERROR_REPLY = "Sorry, that action failed. Please try again."
BUDGET_REPLY = "I couldn't finish this request in one turn. Please try again."


def _tool_content(result: dict[str, Any]) -> str:
    """Keep a tool message valid JSON even when its payload is very large."""
    encoded = json.dumps(result, default=str)
    if len(encoded) <= MAX_TOOL_RESULT_CHARS:
        return encoded
    return json.dumps(
        {
            "success": result.get("success", False),
            "truncated": True,
            "summary": encoded[: MAX_TOOL_RESULT_CHARS - 100],
        }
    )


def _matches_required_input(calls: list[dict[str, str]], required: RequiredHumanInput) -> bool:
    if len(calls) != 1 or calls[0]["name"] != required.tool_name:
        return False
    try:
        return json.loads(calls[0]["arguments"]) == required.arguments
    except (ValueError, TypeError):
        return False


class AgentLoop:
    """Ask the model for decisions and execute requested tools in order."""

    def __init__(
        self,
        settings: LLMSettings,
        *,
        tool_schemas: list[dict[str, Any]] | None = None,
        execute_tool: (
            Callable[[str, dict[str, Any]], Awaitable[ToolExecution]] | None
        ) = None,
        create_stream: Callable[..., Awaitable[Any]] = create_llm_stream,
        on_activity: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        take_steer: Callable[[], Awaitable[dict[str, str] | None]] | None = None,
        before_model_call: Callable[[], Awaitable[None]] | None = None,
        turn_id: str | None = None,
    ) -> None:
        self.settings = settings
        self.tool_schemas = tool_schemas or []
        self.execute_tool = execute_tool
        self.create_stream = create_stream
        self.on_activity = on_activity
        self.take_steer = take_steer
        self.before_model_call = before_model_call
        self.turn_id = turn_id or str(uuid.uuid4())
        self.activity_sequence = 0

    async def _apply_steer(self, messages: list[dict[str, Any]]) -> bool:
        if self.take_steer is None:
            return False
        instruction = await self.take_steer()
        if instruction is None:
            return False
        messages.append(instruction)
        return True

    async def _activity(
        self,
        step_id: str,
        kind: str,
        action: str | None,
        label: str,
        status: str,
        **extra: Any,
    ) -> int:
        """Send a sequenced browser-safe status update."""
        self.activity_sequence += 1
        if self.on_activity is not None:
            await self.on_activity(
                {
                    "type": "agent_step",
                    "turn_id": self.turn_id,
                    "step_id": step_id,
                    "sequence": self.activity_sequence,
                    "kind": kind,
                    "action": action,
                    "label": label,
                    "status": status,
                    **extra,
                }
            )
        return self.activity_sequence

    async def _model_reply(
        self, messages: list[dict[str, Any]], *, allow_tools: bool, round_num: int,
        allowed_tool: str | None = None,
    ) -> tuple[str, list[dict[str, str]]]:
        """Buffer one provider response, including fragmented tool arguments."""
        schemas = self.tool_schemas if allow_tools else []
        if allowed_tool is not None:
            schemas = [item for item in schemas if item.get("function", {}).get("name") == allowed_tool]
        stream = await self.create_stream(
            self.settings,
            messages,
            # Provider adapters may normalize schemas in place. Give each call
            # its own copy so validation keeps the original registry intact.
            deepcopy(schemas),
            observability_metadata={
                "generation_name": "agent-decision",
                "round": round_num,
            },
        )
        parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if getattr(delta, "content", None):
                parts.append(delta.content)
            for fragment in getattr(delta, "tool_calls", None) or []:
                slot = calls.setdefault(
                    fragment.index, {"id": "", "name": "", "arguments": ""}
                )
                if fragment.id:
                    slot["id"] = fragment.id
                function = fragment.function
                if function and function.name:
                    slot["name"] = function.name
                if function and function.arguments:
                    slot["arguments"] += function.arguments
        return "".join(parts), [calls[index] for index in sorted(calls)]

    async def _explain_failure(
        self, messages: list[dict[str, Any]], round_num: int
    ) -> TurnResult:
        """Give the model one tool-free chance to explain a failed action."""
        try:
            step_id = f"{self.turn_id}:{round_num}:decision"
            await self._activity(
                step_id, "decision", None, "Choosing the next action", "in_progress"
            )
            if self.before_model_call is not None:
                await self.before_model_call()
            reply, calls = await self._model_reply(
                messages, allow_tools=False, round_num=round_num
            )
        except Exception:
            await self._activity(
                step_id, "decision", None, "Choosing the next action", "failed"
            )
            logger.exception("tool failure explanation model call failed")
            return TurnResult(TOOL_ERROR_REPLY, TurnOutcome.MODEL_FAILED)
        await self._activity(
            step_id, "decision", None, "Choosing the next action", "completed"
        )
        if calls or not reply.strip():
            return TurnResult(TOOL_ERROR_REPLY, TurnOutcome.MODEL_FAILED)
        return TurnResult(reply, TurnOutcome.TOOL_FAILED)

    async def _request_required_input(
        self, messages: list[dict[str, Any]], required: RequiredHumanInput, round_num: int,
        *, try_model: bool,
    ) -> TurnResult:
        if self.execute_tool is None:
            return TurnResult(TOOL_ERROR_REPLY, TurnOutcome.TOOL_FAILED)

        if try_model:
            decision_id = f"{self.turn_id}:{round_num}:decision"
            await self._activity(
                decision_id, "decision", None, "Choosing the next action", "in_progress",
            )
            try:
                if self.before_model_call is not None:
                    await self.before_model_call()
                _, calls = await self._model_reply(
                    [{
                        "role": "system",
                        "content": "Call this required tool with the exact arguments: "
                        + json.dumps(required.as_next_action()),
                    }, *messages],
                    allow_tools=True, round_num=round_num, allowed_tool=required.tool_name,
                )
            except Exception:
                logger.exception("model call for required input failed")
                await self._activity(
                    decision_id, "decision", None, "Choosing the next action", "failed",
                )
            else:
                if not _matches_required_input(calls, required):
                    logger.info("using backend fallback for required input")
                await self._activity(
                    decision_id, "decision", None, "Choosing the next action", "completed",
                )

        step_id = f"{self.turn_id}:{round_num}:required-input"
        label = tool_label(required.tool_name)
        await self._activity(step_id, "tool", required.tool_name, label, "in_progress")
        execution = await self.execute_tool(required.tool_name, required.arguments)
        if not execution.result.get("success") or not execution.awaiting_input:
            await self._activity(step_id, "tool", required.tool_name, label, "failed")
            return TurnResult(TOOL_ERROR_REPLY, TurnOutcome.TOOL_FAILED)
        await self._activity(step_id, "tool", required.tool_name, label, "waiting_for_input")
        return TurnResult(
            required.question, TurnOutcome.AWAITING_INPUT,
            input_purpose=required.purpose, question_location_version=required.location_version,
        )

    async def run(self, turn: TurnInput) -> TurnResult:
        """Continue until a final answer, human input, failure, or safety limit."""
        required_input = turn.required_human_input
        if not self.settings.enabled and required_input is None:
            return TurnResult(MODEL_ERROR_REPLY, TurnOutcome.MODEL_FAILED)

        messages = [dict(message) for message in turn.messages]
        seen_actions: set[tuple[str, str]] = set()
        for round_num in range(1, MAX_TOOL_ROUNDS + 1):
            if required_input is not None:
                return await self._request_required_input(
                    messages, required_input, round_num, try_model=self.settings.enabled,
                )
            await self._apply_steer(messages)
            decision_id = f"{self.turn_id}:{round_num}:decision"
            await self._activity(
                decision_id, "decision", None, "Choosing the next action", "in_progress"
            )
            try:
                if self.before_model_call is not None:
                    await self.before_model_call()
                reply, calls = await self._model_reply(
                    messages, allow_tools=True, round_num=round_num
                )
            except Exception:
                await self._activity(
                    decision_id, "decision", None, "Choosing the next action", "failed"
                )
                logger.exception("agent model call failed in round %s", round_num)
                return TurnResult(MODEL_ERROR_REPLY, TurnOutcome.MODEL_FAILED)
            await self._activity(
                decision_id, "decision", None, "Choosing the next action", "completed"
            )

            # A model request already in flight cannot see a newly saved event.
            # Discard that response before acting on its tools or visible text.
            if await self._apply_steer(messages):
                if round_num == MAX_TOOL_ROUNDS:
                    return TurnResult("", TurnOutcome.STEER_DEFERRED)
                continue

            if not calls:
                if not reply.strip():
                    return TurnResult(MODEL_ERROR_REPLY, TurnOutcome.MODEL_FAILED)
                return TurnResult(reply, TurnOutcome.COMPLETED)

            # Tool-round prose is held until the requested actions succeed.
            normalized = [
                {
                    "id": call["id"] or f"call_{round_num}_{index}",
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": call["arguments"] or "{}",
                    },
                }
                for index, call in enumerate(calls)
            ]
            messages.append(
                {
                    "role": "assistant",
                    "content": reply or None,
                    "tool_calls": normalized,
                }
            )

            failed = False
            awaiting_input = False
            approval_event = None
            input_question = ""
            input_purpose = None
            input_role = None
            pending_steer: dict[str, str] | None = None
            for index, call in enumerate(normalized):
                name = call["function"]["name"]
                step_id = f"{self.turn_id}:{round_num}:{index}"
                label = tool_label(name)
                if (
                    pending_steer is None and not failed and not awaiting_input
                    and approval_event is None and required_input is None
                    and self.take_steer is not None
                ):
                    pending_steer = await self.take_steer()
                try:
                    arguments = json.loads(call["function"]["arguments"])
                    if not isinstance(arguments, dict):
                        raise ValueError("arguments must be an object")
                except (ValueError, TypeError):
                    arguments = None

                fingerprint = (name, json.dumps(arguments, sort_keys=True))
                if pending_steer is not None:
                    result = {
                        "success": False, "tool": name,
                        "error": "skipped because backend state changed",
                    }
                    status = "skipped"
                elif failed or awaiting_input or approval_event is not None or required_input is not None:
                    result = {"success": False, "tool": name, "error": "skipped"}
                    status = "skipped"
                elif index >= MAX_TOOL_CALLS_PER_ROUND:
                    result = {
                        "success": False,
                        "tool": name,
                        "error": "tool-call limit reached for this model round",
                    }
                    failed = True
                    status = "failed"
                elif arguments is None:
                    result = {
                        "success": False,
                        "tool": name,
                        "error": "invalid JSON arguments",
                    }
                    failed = True
                    status = "failed"
                elif fingerprint in seen_actions:
                    result = {
                        "success": False,
                        "tool": name,
                        "error": "repeated action in this turn",
                    }
                    failed = True
                    status = "failed"
                elif self.execute_tool is None:
                    result = {
                        "success": False,
                        "tool": name,
                        "error": "tool execution unavailable",
                    }
                    failed = True
                    status = "failed"
                else:
                    seen_actions.add(fingerprint)
                    await self._activity(step_id, "tool", name, label, "in_progress")
                    if hasattr(self.execute_tool, "set_attempt_callback"):

                        async def attempt_update(status: str, **extra: Any) -> None:
                            await self._activity(
                                step_id, "tool", name, label, status, **extra
                            )

                        self.execute_tool.set_attempt_callback(attempt_update)
                    try:
                        execution = await self.execute_tool(name, arguments)
                    finally:
                        if hasattr(self.execute_tool, "set_attempt_callback"):
                            self.execute_tool.set_attempt_callback(None)
                    result = execution.result
                    awaiting_input = execution.awaiting_input
                    approval_event = execution.approval_event
                    if awaiting_input:
                        input_question = result["data"]["question"]
                        input_purpose = execution.input_purpose
                        input_role = execution.input_role
                    failed = not result.get("success", False)
                    if not failed:
                        required_input = execution.required_human_input
                    status = (
                        "waiting_for_input" if awaiting_input else
                        "waiting_for_approval" if approval_event is not None else
                        "uncertain" if result.get("failure_kind") == "uncertain" else
                        "completed" if result.get("success") else "failed"
                    )

                sequence = await self._activity(step_id, "tool", name, label, status)
                if approval_event is not None and status == "waiting_for_approval":
                    approval_event.update(
                        turn_id=self.turn_id, step_id=step_id,
                        activity_sequence=sequence,
                    )

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "name": name,
                        "content": _tool_content(result),
                    }
                )

            if pending_steer is not None:
                # Every proposed call has a result, including calls we skipped,
                # before the trusted instruction reaches the next model request.
                messages.append(pending_steer)
                if round_num == MAX_TOOL_ROUNDS:
                    return TurnResult("", TurnOutcome.STEER_DEFERRED)
                continue
            if awaiting_input:
                if await self._apply_steer(messages):
                    continue
                return TurnResult(
                    input_question, TurnOutcome.AWAITING_INPUT,
                    input_purpose=input_purpose, input_role=input_role,
                )
            if approval_event is not None:
                # The approval request is already persisted. Do not consume a
                # steer here and hide that protected side effect from the rider.
                # A committed event stays pending for a separate turn.
                return TurnResult("", TurnOutcome.AWAITING_APPROVAL, approval_event)
            if failed:
                explanation = await self._explain_failure(messages, round_num + 1)
                if await self._apply_steer(messages):
                    if round_num == MAX_TOOL_ROUNDS:
                        return TurnResult("", TurnOutcome.STEER_DEFERRED)
                    continue
                return explanation

        if required_input is not None:
            return await self._request_required_input(
                messages, required_input, MAX_TOOL_ROUNDS + 1, try_model=False,
            )
        if await self._apply_steer(messages):
            return TurnResult("", TurnOutcome.STEER_DEFERRED)
        logger.warning("agent turn exhausted %s model rounds", MAX_TOOL_ROUNDS)
        return TurnResult(BUDGET_REPLY, TurnOutcome.BUDGET_EXHAUSTED)
