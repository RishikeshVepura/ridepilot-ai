"""Contract tests for the isolated model/tool decision loop."""

import json
import unittest
from types import SimpleNamespace

from agent.loop import AgentLoop
from agent.types import RequiredHumanInput, ToolExecution, TurnInput, TurnOutcome
from core.llm_config import LLMSettings


def chunk(content=None, calls=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=content, tool_calls=calls)
            )
        ]
    )


def call(index, name, arguments="{}", call_id=None):
    return SimpleNamespace(
        index=index,
        id=call_id or f"call_{index}",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


class AgentLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = LLMSettings(
            provider="ollama",
            api_key=None,
            model="ollama/test",
            api_base="http://local",
            max_tokens=128,
            temperature=0.3,
        )

    async def test_required_input_after_selection_skips_bundled_confirmation(self):
        required = RequiredHumanInput(
            "Are both locations correct?", "pickup_dropoff_confirmation", location_version=9,
        )
        schemas = [
            {"type": "function", "function": {"name": name}}
            for name in ("select_location_candidate", "request_human_input", "confirm_pickup_dropoff")
        ]
        requests = []
        executed = []

        async def create_stream(settings, messages, offered, **kwargs):
            requests.append((messages, offered))

            async def stream():
                if len(requests) == 1:
                    yield chunk(calls=[
                        call(0, "select_location_candidate"),
                        call(1, "confirm_pickup_dropoff"),
                    ])
                else:
                    yield chunk(calls=[call(0, "request_human_input", json.dumps(required.arguments))])

            return stream()

        async def execute(name, arguments):
            executed.append((name, arguments))
            if name == "select_location_candidate":
                return ToolExecution(
                    {"success": True, "data": {"next_action": required.as_next_action()}},
                    required_human_input=required,
                )
            return ToolExecution({"success": True}, awaiting_input=True, input_purpose=required.purpose)

        result = await AgentLoop(
            self.settings, tool_schemas=schemas, execute_tool=execute, create_stream=create_stream,
        ).run(TurnInput([{"role": "user", "content": "option 1"}]))
        self.assertEqual(executed, [
            ("select_location_candidate", {}), ("request_human_input", required.arguments),
        ])
        self.assertEqual(requests[1][1], [schemas[1]])
        self.assertEqual(json.loads(requests[1][0][-1]["content"])["error"], "skipped")
        self.assertEqual(result.reply, required.question)
        self.assertEqual(result.outcome, TurnOutcome.AWAITING_INPUT)
        self.assertEqual(result.question_location_version, 9)

    async def test_required_input_from_card_uses_backend_fallback_for_invalid_model_responses(self):
        required = RequiredHumanInput(
            "Are both locations correct?", "pickup_dropoff_confirmation", location_version=10,
        )
        for response in (
            chunk("Does this look correct?"),
            chunk(calls=[call(0, "confirm_pickup_dropoff")]),
            chunk(calls=[call(0, "request_human_input", '{"purpose":"candidate_selection"}')]),
            chunk(calls=[call(0, "request_human_input", "{")]),
            ConnectionError("model unavailable"),
        ):
            with self.subTest(response=response):
                executed = []

                async def create_stream(*args, **kwargs):
                    async def stream():
                        if isinstance(response, Exception):
                            raise response
                        yield response
                    return stream()

                async def execute(name, arguments):
                    executed.append((name, arguments))
                    return ToolExecution({"success": True}, awaiting_input=True)

                result = await AgentLoop(
                    self.settings, create_stream=create_stream, execute_tool=execute,
                ).run(TurnInput([{"role": "user", "content": "Follow up"}], required))
                self.assertEqual(executed, [("request_human_input", required.arguments)])
                self.assertEqual(result.reply, required.question)
                self.assertEqual(result.input_purpose, required.purpose)
                self.assertEqual(result.question_location_version, 10)

    async def test_advisory_next_action_does_not_gate_the_model(self):
        responses = [
            chunk(calls=[call(0, "search_location")]),
            chunk("I found a match."),
        ]

        async def create_stream(*args, **kwargs):
            async def stream():
                yield responses.pop(0)
            return stream()

        async def execute(name, arguments):
            self.assertEqual(name, "search_location")
            return ToolExecution({"success": True, "data": {
                "next_action": {"tool": "request_human_input", "arguments": {"purpose": "location_detail"}},
            }})

        result = await AgentLoop(
            self.settings, create_stream=create_stream, execute_tool=execute,
        ).run(TurnInput([{"role": "user", "content": "Find this place"}]))
        self.assertEqual(result.outcome, TurnOutcome.COMPLETED)
        self.assertEqual(result.reply, "I found a match.")

    async def test_tool_round_text_is_not_visible(self):
        requests = []
        rounds = [
            [chunk("I'll book it", [call(0, "do_work")])],
            [chunk("Done.")],
        ]

        async def create_stream(settings, messages, schemas, **kwargs):
            requests.append((messages, schemas))

            async def stream():
                for item in rounds[len(requests) - 1]:
                    yield item

            return stream()

        async def execute(name, args):
            return ToolExecution({"success": True, "data": {"id": "123"}})

        result = await AgentLoop(
            self.settings,
            tool_schemas=[{"type": "function"}],
            execute_tool=execute,
            create_stream=create_stream,
        ).run(TurnInput([{"role": "user", "content": "book"}]))

        self.assertEqual(result.outcome, TurnOutcome.COMPLETED)
        self.assertEqual(result.reply, "Done.")
        self.assertEqual(requests[1][0][-1]["role"], "tool")
        self.assertEqual(requests[1][0][-1]["tool_call_id"], "call_0")

    async def test_activity_tracks_decision_and_tool_result_in_order(self):
        events = []
        model_rounds = 0

        async def create_stream(settings, messages, schemas, **kwargs):
            nonlocal model_rounds
            model_rounds += 1

            async def stream():
                if model_rounds == 1:
                    yield chunk(calls=[call(0, "fetch_quotes")])
                else:
                    yield chunk("Here are your options.")

            return stream()

        async def execute(name, args):
            return ToolExecution({"success": True, "tool": name})

        async def on_activity(event):
            events.append(event)

        result = await AgentLoop(
            self.settings, execute_tool=execute, create_stream=create_stream,
            on_activity=on_activity, turn_id="turn-1",
        ).run(TurnInput([{"role": "user", "content": "find rides"}]))

        self.assertEqual(result.outcome, TurnOutcome.COMPLETED)
        self.assertEqual(
            [(e["kind"], e["status"]) for e in events],
            [
                ("decision", "in_progress"), ("decision", "completed"),
                ("tool", "in_progress"), ("tool", "completed"),
                ("decision", "in_progress"), ("decision", "completed"),
            ],
        )
        self.assertEqual(events[2]["label"], "Checking ride options")
        self.assertEqual([e["sequence"] for e in events], list(range(1, 7)))

    async def test_retry_attempt_is_visible_before_tool_success(self):
        events = []
        model_rounds = 0

        async def create_stream(settings, messages, schemas, **kwargs):
            nonlocal model_rounds
            model_rounds += 1

            async def stream():
                if model_rounds == 1:
                    yield chunk(calls=[call(0, "get_booking_events")])
                else:
                    yield chunk("Done.")

            return stream()

        class RetryExecutor:
            callback = None

            def set_attempt_callback(self, callback):
                self.callback = callback

            async def __call__(self, name, args):
                await self.callback(
                    "retrying", attempt=2, max_attempts=3,
                    last_attempt={"number": 1, "status": "failed"},
                )
                await self.callback("in_progress", attempt=2, max_attempts=3)
                return ToolExecution({"success": True, "tool": name})

        async def on_activity(event):
            events.append(event)

        await AgentLoop(
            self.settings, execute_tool=RetryExecutor(), create_stream=create_stream,
            on_activity=on_activity, turn_id="turn-2",
        ).run(TurnInput([{"role": "user", "content": "status"}]))

        tool_events = [event for event in events if event["kind"] == "tool"]
        self.assertEqual(
            [event["status"] for event in tool_events],
            ["in_progress", "retrying", "in_progress", "completed"],
        )
        self.assertEqual(tool_events[1]["last_attempt"]["number"], 1)

    async def test_approval_pauses_without_executing_later_tools(self):
        calls_made = []

        async def create_stream(settings, messages, schemas, **kwargs):
            async def stream():
                yield chunk(calls=[call(0, "confirm_booking"), call(1, "cancel_booking")])

            return stream()

        async def execute(name, args):
            calls_made.append(name)
            return ToolExecution(
                {"success": True, "tool": name},
                approval_event={"type": "approval_request", "request_id": "abc"},
            )

        result = await AgentLoop(
            self.settings,
            tool_schemas=[{"type": "function"}],
            execute_tool=execute,
            create_stream=create_stream,
        ).run(TurnInput([{"role": "user", "content": "book"}]))

        self.assertEqual(result.outcome, TurnOutcome.AWAITING_APPROVAL)
        self.assertEqual(result.approval_event["request_id"], "abc")
        self.assertEqual(calls_made, ["confirm_booking"])

    async def test_provider_schema_changes_do_not_mutate_tool_registry(self):
        schemas = [
            {
                "type": "function",
                "function": {
                    "name": "do_work",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

        async def create_stream(settings, messages, offered_schemas, **kwargs):
            offered_schemas[0]["function"]["parameters"].pop("properties")

            async def stream():
                yield chunk("Done.")

            return stream()

        result = await AgentLoop(
            self.settings,
            tool_schemas=schemas,
            create_stream=create_stream,
        ).run(TurnInput([{"role": "user", "content": "go"}]))

        self.assertEqual(result.outcome, TurnOutcome.COMPLETED)
        self.assertEqual(schemas[0]["function"]["parameters"]["properties"], {})

    async def test_terminal_failure_skips_remaining_calls_and_disables_tools(self):
        requests = []
        executed = []
        rounds = [
            [chunk(calls=[call(0, "first"), call(1, "second")])],
            [chunk("The action failed.")],
        ]

        async def create_stream(settings, messages, schemas, **kwargs):
            requests.append((messages, schemas))

            async def stream():
                for item in rounds[len(requests) - 1]:
                    yield item

            return stream()

        async def execute(name, args):
            executed.append(name)
            return ToolExecution({"success": False, "error": "backend down"})

        result = await AgentLoop(
            self.settings,
            tool_schemas=[{"type": "function"}],
            execute_tool=execute,
            create_stream=create_stream,
        ).run(TurnInput([{"role": "user", "content": "go"}]))

        self.assertEqual(result.outcome, TurnOutcome.TOOL_FAILED)
        self.assertEqual(executed, ["first"])
        self.assertEqual(requests[1][1], [])
        tools = [m for m in requests[1][0] if m["role"] == "tool"]
        self.assertEqual(len(tools), 2)
        self.assertEqual(json.loads(tools[1]["content"])["error"], "skipped")

    async def test_human_input_pauses_with_question_without_followup_model_call(self):
        requests = []

        async def create_stream(settings, messages, schemas, **kwargs):
            requests.append(messages)

            async def stream():
                yield chunk(calls=[call(0, "request_human_input", '{"question":"Where to?"}')])

            return stream()

        async def execute(name, args):
            return ToolExecution(
                {"success": True, "data": {"question": "Where to?"}},
                awaiting_input=True,
            )

        result = await AgentLoop(
            self.settings,
            tool_schemas=[{"type": "function"}],
            execute_tool=execute,
            create_stream=create_stream,
        ).run(TurnInput([{"role": "user", "content": "go"}]))

        self.assertEqual(result.outcome, TurnOutcome.AWAITING_INPUT)
        self.assertEqual(result.reply, "Where to?")
        self.assertEqual(len(requests), 1)

    async def test_location_question_purpose_reaches_chat_service(self):
        async def create_stream(settings, messages, schemas, **kwargs):
            async def stream():
                yield chunk(calls=[call(
                    0, "request_human_input",
                    '{"question":"Which drop-off?","purpose":"candidate_selection","role":"dropoff"}',
                )])
            return stream()

        async def execute(name, args):
            return ToolExecution(
                {"success": True, "data": {"question": args["question"]}},
                awaiting_input=True,
                input_purpose=args["purpose"], input_role=args["role"],
            )

        result = await AgentLoop(
            self.settings, tool_schemas=[{"type": "function"}],
            execute_tool=execute, create_stream=create_stream,
        ).run(TurnInput([{"role": "user", "content": "Olive Garden"}]))
        self.assertEqual(result.outcome, TurnOutcome.AWAITING_INPUT)
        self.assertEqual(result.input_purpose, "candidate_selection")
        self.assertEqual(result.input_role, "dropoff")

    async def test_interrupted_model_stream_drops_partial_text(self):
        async def create_stream(settings, messages, schemas, **kwargs):
            async def stream():
                yield chunk("Partial")
                raise ConnectionError("lost")

            return stream()

        result = await AgentLoop(
            self.settings, create_stream=create_stream
        ).run(TurnInput([{"role": "user", "content": "hello"}]))
        self.assertEqual(result.outcome, TurnOutcome.MODEL_FAILED)
        self.assertNotIn("Partial", result.reply)

    async def test_repeated_action_is_stopped_before_second_execution(self):
        requests = []
        executed = []

        async def create_stream(settings, messages, schemas, **kwargs):
            requests.append(messages)

            async def stream():
                if len(requests) <= 2:
                    yield chunk(calls=[call(0, "same_action")])
                else:
                    yield chunk("The repeated action was stopped.")

            return stream()

        async def execute(name, args):
            executed.append(name)
            return ToolExecution({"success": True})

        result = await AgentLoop(
            self.settings,
            tool_schemas=[{"type": "function"}],
            execute_tool=execute,
            create_stream=create_stream,
        ).run(TurnInput([{"role": "user", "content": "go"}]))
        self.assertEqual(executed, ["same_action"])
        self.assertEqual(result.outcome, TurnOutcome.TOOL_FAILED)

    async def test_budget_exhaustion_is_not_reported_as_success(self):
        async def create_stream(settings, messages, schemas, **kwargs):
            async def stream():
                index = len(messages)
                yield chunk(calls=[call(0, f"action_{index}")])

            return stream()

        async def execute(name, args):
            return ToolExecution({"success": True})

        result = await AgentLoop(
            self.settings,
            tool_schemas=[{"type": "function"}],
            execute_tool=execute,
            create_stream=create_stream,
        ).run(TurnInput([{"role": "user", "content": "go"}]))
        self.assertEqual(result.outcome, TurnOutcome.BUDGET_EXHAUSTED)

    async def test_steer_during_model_request_discards_old_final_reply(self):
        pending = []
        requests = []

        async def create_stream(settings, messages, schemas, **kwargs):
            requests.append([dict(item) for item in messages])

            async def stream():
                if len(requests) == 1:
                    pending.append({"role": "system", "content": "Backend state changed"})
                    yield chunk("Old answer")
                else:
                    yield chunk("Updated answer")

            return stream()

        async def take_steer():
            return pending.pop(0) if pending else None

        result = await AgentLoop(
            self.settings, create_stream=create_stream, take_steer=take_steer,
        ).run(TurnInput([{"role": "user", "content": "go"}]))

        self.assertEqual(result.reply, "Updated answer")
        self.assertEqual(requests[1][-1]["content"], "Backend state changed")

    async def test_steer_during_tool_keeps_result_and_skips_old_next_call(self):
        pending = []
        requests = []
        executed = []

        async def create_stream(settings, messages, schemas, **kwargs):
            requests.append([dict(item) for item in messages])

            async def stream():
                if len(requests) == 1:
                    yield chunk(calls=[call(0, "first"), call(1, "second")])
                else:
                    yield chunk("Reconsidered.")

            return stream()

        async def execute(name, args):
            executed.append(name)
            pending.append({"role": "system", "content": "State changed mid-tool"})
            return ToolExecution({"success": True, "tool": name})

        async def take_steer():
            return pending.pop(0) if pending else None

        result = await AgentLoop(
            self.settings, create_stream=create_stream, execute_tool=execute,
            take_steer=take_steer,
        ).run(TurnInput([{"role": "user", "content": "go"}]))

        self.assertEqual(result.reply, "Reconsidered.")
        self.assertEqual(executed, ["first"])
        tool_messages = [m for m in requests[1] if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 2)
        self.assertTrue(json.loads(tool_messages[0]["content"])["success"])
        self.assertIn("skipped", json.loads(tool_messages[1]["content"])["error"])
        self.assertEqual(requests[1][-1]["content"], "State changed mid-tool")

    async def test_last_round_steer_is_deferred_without_old_reply(self):
        pending = []
        requests = []

        async def create_stream(settings, messages, schemas, **kwargs):
            requests.append(messages)

            async def stream():
                if len(requests) < 8:
                    yield chunk(calls=[call(0, f"read_{len(requests)}")])
                else:
                    pending.append({"role": "system", "content": "Late change"})
                    yield chunk("Stale reply")

            return stream()

        async def execute(name, args):
            return ToolExecution({"success": True})

        async def take_steer():
            return pending.pop(0) if pending else None

        result = await AgentLoop(
            self.settings, create_stream=create_stream, execute_tool=execute,
            take_steer=take_steer,
        ).run(TurnInput([{"role": "user", "content": "go"}]))

        self.assertEqual(len(requests), 8)
        self.assertEqual(result.outcome, TurnOutcome.STEER_DEFERRED)
        self.assertEqual(result.reply, "")

    async def test_steer_during_approval_tool_remains_for_another_turn(self):
        pending = []

        async def create_stream(settings, messages, schemas, **kwargs):
            async def stream():
                yield chunk(calls=[call(0, "confirm_booking")])
            return stream()

        async def execute(name, args):
            pending.append({"role": "system", "content": "New backend state"})
            return ToolExecution(
                {"success": True, "tool": name},
                approval_event={"type": "approval_request", "request_id": "abc"},
            )

        async def take_steer():
            return pending.pop(0) if pending else None

        result = await AgentLoop(
            self.settings, create_stream=create_stream, execute_tool=execute,
            take_steer=take_steer,
        ).run(TurnInput([{"role": "user", "content": "book"}]))

        self.assertEqual(result.outcome, TurnOutcome.AWAITING_APPROVAL)
        self.assertEqual(result.approval_event["request_id"], "abc")
        self.assertEqual(len(pending), 1)


if __name__ == "__main__":
    unittest.main()
