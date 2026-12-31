"""Agent-facing location argument and result contract tests."""

from __future__ import annotations

import os
import json
import unittest
import uuid
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from services.location_service import LocationOutcome
from agent.tool_executor import ToolExecutor
from agent.loop import AgentLoop
from agent.types import TurnInput, TurnOutcome
from core.llm_config import LLMSettings
from tools.context import RideTurnContext
from tools.location import compact_search_location_result, run_location_tool
from tools.registry import validate_tool_call


class LocationToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.context = RideTurnContext("rider", uuid.uuid4(), user_message="second one")
        tracing = patch("agent.tool_executor.get_client")
        tracing.start()
        self.addCleanup(tracing.stop)

    async def test_deferred_destination_guides_agent_to_pickup(self) -> None:
        service = AsyncMock()
        service.search_point.return_value = LocationOutcome(
            role="dropoff", status="NEEDS_DETAIL",
            trip_status="WAITING_FOR_POINTS", version=2, generation=1,
            candidates=(), needed_detail="pickup_required", error_code=None,
        )
        service.get_snapshot.return_value = {
            "version": 2, "dropoff": {"label": None}, "pickup": {},
        }
        result, snapshot = await run_location_tool(
            "search_location", {"role": "dropoff", "query": "Olive Garden"},
            self.context, service, expected_version=0,
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["data"]["next_step"], "resolve_pickup")
        self.assertEqual(result["data"]["next_role"], "pickup")
        self.assertIn("pickup address", result["data"]["next_question"])
        self.assertIn("current location", result["data"]["next_question"])
        self.assertEqual(result["data"]["options"], [])
        self.assertEqual(snapshot["version"], 2)

    def test_model_cannot_supply_provider_category_or_invalid_choice(self) -> None:
        with self.assertRaises(ValueError):
            validate_tool_call("search_location", {
                "role": "dropoff", "query": "Olive Garden",
                "category": "catering.restaurant",
            }, self.context)
        with self.assertRaises(ValueError):
            validate_tool_call("select_location_candidate", {
                "role": "dropoff", "option_number": True,
            }, self.context)
        with self.assertRaises(ValueError):
            validate_tool_call("request_human_input", {
                "question": "Which one?", "purpose": "candidate_selection",
            }, self.context)

    def test_pair_confirmation_ignores_role_without_mutating_arguments(self) -> None:
        for extra in ({}, {"role": "pickup"}, {"role": "dropoff"},
                      {"role": "both"}, {"role": None}, {"role": {"ignored": True}}):
            with self.subTest(extra=extra):
                arguments = {
                    "question": "Are the pickup and drop-off correct?",
                    "purpose": "pickup_dropoff_confirmation", **extra,
                }
                original = deepcopy(arguments)
                normalized = validate_tool_call("request_human_input", arguments, self.context)
                self.assertEqual(normalized, {
                    "question": "Are the pickup and drop-off correct?",
                    "purpose": "pickup_dropoff_confirmation",
                })
                self.assertEqual(arguments, original)

    def test_other_question_validation_remains_strict(self) -> None:
        for purpose in ("candidate_selection", "location_detail"):
            normalized = validate_tool_call("request_human_input", {
                "question": "Which pickup?", "purpose": purpose, "role": "pickup",
            }, self.context)
            self.assertEqual(normalized["role"], "pickup")
            with self.assertRaisesRegex(ValueError, "role has an unsupported value"):
                validate_tool_call("request_human_input", {
                    "question": "Which pickup?", "purpose": purpose, "role": "both",
                }, self.context)
        for arguments in (
            {"purpose": "pickup_dropoff_confirmation", "role": "dropoff"},
            {"question": " ", "purpose": "pickup_dropoff_confirmation", "role": "dropoff"},
            {"question": "Confirm?", "purpose": "pickup_dropoff_confirmation", "extra": True},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                validate_tool_call("request_human_input", arguments, self.context)

    async def test_executor_uses_normalized_pair_confirmation_question(self) -> None:
        executor = ToolExecutor(self.context, None, AsyncMock())
        arguments = {
            "question": "  Are the pickup and drop-off correct?  ",
            "purpose": "pickup_dropoff_confirmation", "role": "dropoff",
        }
        execution = await executor("request_human_input", arguments)
        self.assertTrue(execution.result["success"])
        self.assertTrue(execution.awaiting_input)
        self.assertEqual(execution.input_purpose, "pickup_dropoff_confirmation")
        self.assertIsNone(execution.input_role)
        self.assertEqual(execution.result["data"]["question"], "Are the pickup and drop-off correct?")
        self.assertEqual(arguments["role"], "dropoff")

    async def test_saved_detail_tool_passes_only_rider_answer(self) -> None:
        service = AsyncMock()
        service.provide_detail.return_value = LocationOutcome(
            role="dropoff", status="AWAITING_SELECTION",
            trip_status="WAITING_FOR_POINTS", version=4, generation=2,
            candidates=({
                "ordinal": 1, "label": "Olive Garden, Phoenix, AZ",
                "lat": 33.4, "lng": -112.1, "provider_id": "private",
            },), needed_detail=None, error_code=None,
        )
        service.get_snapshot.return_value = {
            "version": 4, "dropoff": {"label": None}, "pickup": {},
        }
        result, snapshot = await run_location_tool(
            "provide_location_detail", {"role": "dropoff", "answer": "Phoenix"},
            self.context, service, expected_version=2,
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["data"]["options"], [{
            "number": 1, "label": "Olive Garden, Phoenix, AZ",
        }])
        self.assertNotIn("provider_id", str(result))
        self.assertNotIn("lat", str(result))
        self.assertEqual(snapshot["version"], 4)
        service.provide_detail.assert_awaited_once_with(
            self.context.chat_session_id, "rider", "dropoff", "Phoenix",
            expected_version=2, user_message_id=None,
        )

    async def test_version_change_after_search_is_rejected(self) -> None:
        service = AsyncMock()
        service.search_point.return_value = LocationOutcome(
            role="pickup", status="NEEDS_DETAIL",
            trip_status="WAITING_FOR_POINTS", version=3, generation=1,
            candidates=(), needed_detail="locality_or_pickup", error_code=None,
        )
        service.get_snapshot.return_value = {"version": 4}
        result, snapshot = await run_location_tool(
            "search_location", {"role": "pickup", "query": "Olive Garden"},
            self.context, service, expected_version=1,
        )
        self.assertFalse(result["success"])
        self.assertIsNone(snapshot)

    async def test_location_edit_clears_same_turn_quote_link(self) -> None:
        service = AsyncMock()
        service.search_point.return_value = LocationOutcome(
            role="pickup", status="NEEDS_DETAIL",
            trip_status="WAITING_FOR_POINTS", version=1, generation=1,
            candidates=(), needed_detail="locality_or_pickup", error_code=None,
        )
        service.get_snapshot.return_value = {
            "version": 1, "pickup": {"label": None}, "dropoff": {},
        }
        publisher = AsyncMock()
        context = RideTurnContext(
            "rider", uuid.uuid4(), quote_session_id=uuid.uuid4(),
            location_version=0,
        )
        executor = ToolExecutor(context, None, publisher, service)
        edited = await executor("search_location", {
            "role": "pickup", "query": "Olive Garden",
        })
        self.assertTrue(edited.result["success"])
        self.assertIsNone(executor.ride_turn_context.quote_session_id)
        blocked = await executor("fetch_quotes", {})
        self.assertFalse(blocked.result["success"])
        self.assertIn("no active quote session", blocked.result["error"])

    async def test_numbered_choice_rejects_mismatched_role(self) -> None:
        service = AsyncMock()
        service.get_snapshot.return_value = {
            "version": 2,
            "pickup": {"status": "AWAITING_SELECTION"},
            "dropoff": {"status": "AWAITING_SELECTION"},
        }
        context = RideTurnContext(
            "rider", uuid.uuid4(), user_message="the second pickup option",
            user_message_id=uuid.uuid4(),
        )
        result, snapshot = await run_location_tool(
            "select_location_candidate",
            {"role": "dropoff", "option_number": 2},
            context, service, expected_version=2,
        )
        self.assertFalse(result["success"])
        self.assertIsNone(snapshot)
        service.select_presented_number.assert_not_awaited()


class LocationToolObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.context = RideTurnContext(
            "rider", uuid.uuid4(), quote_session_id=uuid.uuid4(), location_version=0,
        )
        self.service = AsyncMock()
        self.publisher = AsyncMock()
        self.executor = ToolExecutor(self.context, None, self.publisher, self.service)
        tracing = patch("agent.tool_executor.get_client")
        self.client = tracing.start().return_value
        self.addCleanup(tracing.stop)
        self.observation = MagicMock()
        self.manager = self.client.start_as_current_observation.return_value
        self.manager.__enter__.return_value = self.observation

    async def test_all_four_tools_record_arguments_output_and_version_once(self) -> None:
        for name, arguments in (
            ("search_location", {"role": "pickup", "query": "123 Main St"}),
            ("provide_location_detail", {"role": "pickup", "answer": "Tempe"}),
            ("select_location_candidate", {"role": "pickup", "option_number": 1}),
            ("confirm_pickup_dropoff", {}),
        ):
            with self.subTest(tool=name):
                self.client.reset_mock()
                self.observation.reset_mock()
                self.publisher.reset_mock()
                executor = ToolExecutor(self.context, None, self.publisher, self.service)
                result = {"success": True, "tool": name, "data": {
                    "draft_version": 1, "point_status": "NEEDS_DETAIL",
                    "needed_detail": "locality_or_pickup",
                }}
                snapshot = {"version": 1, "private_snapshot": "not-for-tracing"}
                with patch("agent.tool_executor.run_location_tool", AsyncMock(
                    return_value=(result, snapshot),
                )) as run:
                    execution = await executor(name, arguments)
                if name == "search_location":
                    self.assertEqual(execution.result, {"success": True, "data": {
                        "point_status": "NEEDS_DETAIL", "needed_detail": "locality_or_pickup",
                    }})
                else:
                    self.assertIs(execution.result, result)
                run.assert_awaited_once_with(
                    name, arguments, self.context, self.service, expected_version=0,
                )
                self.client.start_as_current_observation.assert_called_once_with(
                    as_type="tool", name=name, input={
                        "arguments": arguments,
                        "chat_session_id": str(self.context.chat_session_id),
                        "expected_version": 0,
                    },
                )
                update = self.observation.update.call_args.kwargs
                self.assertIs(update["output"], result)
                self.assertEqual(update["level"], "DEFAULT")
                self.assertEqual(update["metadata"]["draft_version"], 1)
                self.assertEqual(update["metadata"]["point_status"], "NEEDS_DETAIL")
                self.assertNotIn("not-for-tracing", str(update))
                self.assertEqual(executor.location_version, 1)
                self.assertIsNone(executor.ride_turn_context.quote_session_id)
                self.publisher.push_trip_locations.assert_awaited_once_with(
                    "rider", self.context.chat_session_id, snapshot,
                )

    async def test_validation_rejection_is_traced_without_unknown_argument_values(self) -> None:
        with patch("agent.tool_executor.run_location_tool", AsyncMock()) as run:
            execution = await self.executor("search_location", {
                "role": "pickup", "query": "Tempe", "api_key": "secret-sentinel",
            })
        self.assertEqual(execution.result["failure_kind"], "invalid_request")
        run.assert_not_awaited()
        self.client.start_as_current_observation.assert_called_once()
        self.assertNotIn("secret-sentinel", str(self.client.mock_calls))
        update = self.observation.update.call_args.kwargs
        self.assertEqual(update["level"], "WARNING")
        self.assertEqual(update["output"]["failure_kind"], execution.result["failure_kind"])
        self.assertEqual(update["output"]["error"], execution.result["error"])
        self.assertEqual(update["output"]["tool"], "search_location")
        self.assertNotIn("tool", execution.result)

    async def test_unavailable_location_state_is_traced_without_executing(self) -> None:
        for service, version in ((None, 0), (self.service, None)):
            with self.subTest(service_missing=service is None):
                self.observation.reset_mock()
                executor = ToolExecutor(
                    RideTurnContext("rider", self.context.chat_session_id, location_version=version),
                    None, self.publisher, service,
                )
                with patch("agent.tool_executor.run_location_tool", AsyncMock()) as run:
                    execution = await executor("search_location", {
                        "role": "pickup", "query": "Tempe",
                    })
                run.assert_not_awaited()
                self.assertFalse(execution.result["success"])
                self.assertEqual(self.observation.update.call_args.kwargs["level"], "WARNING")

    async def test_business_error_is_recorded_without_retry_or_state_changes(self) -> None:
        result = {"success": False, "tool": "search_location",
                  "error": "pickup and drop-off changed", "failure_kind": "business"}
        with patch("agent.tool_executor.run_location_tool", AsyncMock(
            return_value=(result, None),
        )) as run:
            execution = await self.executor("search_location", {
                "role": "pickup", "query": "Tempe",
            })
        run.assert_awaited_once()
        self.assertEqual(execution.result, {
            "success": False, "error": "pickup and drop-off changed", "failure_kind": "business",
        })
        self.assertEqual(self.executor.location_version, 0)
        self.publisher.push_trip_locations.assert_not_awaited()
        update = self.observation.update.call_args.kwargs
        self.assertEqual(update["level"], "WARNING")
        self.assertEqual(update["metadata"]["failure_kind"], "business")

    async def test_unexpected_exception_is_sanitized_and_propagated_without_retry(self) -> None:
        error = RuntimeError("https://example.invalid/?apiKey=secret-sentinel")
        with patch("agent.tool_executor.run_location_tool", AsyncMock(side_effect=error)) as run:
            with self.assertRaises(RuntimeError) as caught:
                await self.executor("search_location", {"role": "pickup", "query": "Tempe"})
        self.assertIs(caught.exception, error)
        run.assert_awaited_once()
        self.assertEqual(self.executor.location_version, 0)
        self.publisher.push_trip_locations.assert_not_awaited()
        update = self.observation.update.call_args.kwargs
        self.assertEqual(update["level"], "ERROR")
        self.assertEqual(update["metadata"]["exception_type"], "RuntimeError")
        self.assertNotIn("secret-sentinel", str(self.observation.mock_calls))
        self.manager.__exit__.assert_called_once_with(None, None, None)

    async def test_lookup_failure_warns_even_when_workflow_envelope_is_successful(self) -> None:
        for code in ("NO_MATCH", "GEOAPIFY_RATE_LIMITED", "GEOAPIFY_UNAVAILABLE"):
            with self.subTest(error_code=code):
                executor = ToolExecutor(self.context, None, self.publisher, self.service)
                result = {"success": True, "tool": "search_location", "data": {
                    "draft_version": 1, "point_status": "LOOKUP_FAILED", "error_code": code,
                }}
                with patch("agent.tool_executor.run_location_tool", AsyncMock(
                    return_value=(result, {"version": 1}),
                )) as run:
                    execution = await executor("search_location", {
                        "role": "pickup", "query": "Synthetic pickup",
                    })
                run.assert_awaited_once()
                self.assertEqual(execution.result, {"success": True, "data": {
                    "point_status": "LOOKUP_FAILED", "error_code": code,
                }})
                self.assertEqual(executor.location_version, 1)
                update = self.observation.update.call_args.kwargs
                self.assertEqual(update["level"], "WARNING")
                self.assertEqual(update["metadata"]["error_code"], code)
                self.assertIs(update["output"], result)

    async def test_publication_failure_does_not_change_successful_tool_result(self) -> None:
        result = {"success": True, "data": {"draft_version": 1, "point_status": "SELECTED"}}
        self.publisher.push_trip_locations.side_effect = RuntimeError("publication failed")
        with patch("agent.tool_executor.run_location_tool", AsyncMock(
            return_value=(result, {"version": 1}),
        )) as run, patch("agent.tool_executor.logger.exception"):
            execution = await self.executor("search_location", {"role": "pickup", "query": "Tempe"})
        run.assert_awaited_once()
        self.assertEqual(execution.result, {"success": True, "data": {"point_status": "SELECTED"}})
        self.assertEqual(self.executor.location_version, 1)
        self.assertEqual(self.observation.update.call_args.kwargs["level"], "DEFAULT")

    async def test_next_model_call_receives_compact_result_and_ui_and_trace_keep_full_details(self) -> None:
        full = {"success": True, "tool": "search_location", "data": {
            "role": "dropoff", "point_status": "NEEDS_DETAIL",
            "trip_status": "WAITING_FOR_POINTS", "draft_version": 2,
            "options": [], "selected_label": None, "needed_detail": "pickup_required",
            "locality_options": [], "error_code": None,
            "next_question": "Where are you starting from?",
            "next_step": "resolve_pickup", "next_role": "pickup",
        }}
        original = deepcopy(full)
        snapshot = {"version": 2, "dropoff": {"query": "Olive Garden"},
                    "pickup": {"status": "MISSING"}}
        requests = []

        async def create_stream(settings, messages, schemas, **kwargs):
            requests.append(deepcopy(messages))
            if len(requests) == 1:
                name, args = "search_location", {"role": "dropoff", "query": "Olive Garden"}
            else:
                name, args = "request_human_input", {
                    "question": "Where are you starting from?", "role": "pickup",
                    "purpose": "location_detail",
                }

            async def stream():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content=None, tool_calls=[SimpleNamespace(
                        index=0, id=f"call-{len(requests)}",
                        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
                    )],
                ))])
            return stream()

        with patch("agent.tool_executor.run_location_tool", AsyncMock(
            return_value=(full, snapshot),
        )):
            result = await AgentLoop(
                LLMSettings(provider="ollama", api_key=None, model="ollama/test",
                            api_base="http://local", max_tokens=128, temperature=0.3),
                execute_tool=self.executor, create_stream=create_stream,
            ).run(TurnInput([{"role": "user", "content": "I want to go to Olive Garden"}]))
        self.assertEqual(result.outcome, TurnOutcome.AWAITING_INPUT)
        self.assertEqual(result.input_role, "pickup")
        message = requests[1][-1]
        self.assertEqual(message["name"], "search_location")
        self.assertEqual(message["tool_call_id"], "call-1")
        self.assertEqual(json.loads(message["content"]), {"success": True, "data": {
            "needed_detail": "pickup_required", "next_question": "Where are you starting from?",
        }})
        self.assertEqual(full, original)
        self.assertIs(self.observation.update.call_args_list[0].kwargs["output"], full)
        self.assertEqual(self.observation.update.call_args_list[0].kwargs["metadata"]["draft_version"], 2)
        self.publisher.push_trip_locations.assert_awaited_once_with(
            "rider", self.context.chat_session_id, snapshot,
        )
        self.assertEqual(self.executor.location_version, 2)


class CompactSearchLocationResultTests(unittest.TestCase):
    def test_candidates_and_ambiguous_city_choices_are_preserved(self) -> None:
        for status, choices in (
            ("AWAITING_SELECTION", {"options": [{"number": 1, "label": "Example pickup"}]}),
            ("NEEDS_DETAIL", {"needed_detail": "ambiguous_locality",
                              "locality_options": ["Tempe, AZ", "Tempe, United States"]}),
        ):
            with self.subTest(status=status):
                full = {"success": True, "tool": "search_location", "data": {
                    "role": "pickup", "point_status": status, "draft_version": 4,
                    "trip_status": "WAITING_FOR_POINTS", "selected_label": None,
                    "error_code": None, "next_question": "Which one?", **choices,
                }}
                before = deepcopy(full)
                compact = compact_search_location_result(full)
                self.assertEqual(compact, {"success": True, "data": {
                    "role": "pickup", "point_status": status, "next_question": "Which one?", **choices,
                }})
                self.assertEqual(full, before)
                self.assertLess(len(json.dumps(compact)), len(json.dumps(full)))

    def test_selection_preserves_confirmation_state(self) -> None:
        for status in ("AWAITING_CONFIRMATION", "CONFIRMED"):
            full = {"success": True, "tool": "search_location", "data": {
                "role": "dropoff", "point_status": "SELECTED",
                "selected_label": "Selected destination", "trip_status": status,
                "draft_version": 6, "options": [],
            }}
            compact = compact_search_location_result(full)
            self.assertEqual(compact["data"]["selected_label"], "Selected destination")
            self.assertEqual(compact["data"]["trip_status"], status)
            self.assertNotIn("draft_version", compact["data"])
            self.assertNotIn("options", compact["data"])

    def test_error_preserves_control_fields(self) -> None:
        full = {"success": False, "tool": "search_location", "error": "Rate limited",
                "failure_kind": "transient", "status_code": 429}
        self.assertEqual(compact_search_location_result(full), {
            "success": False, "error": "Rate limited", "failure_kind": "transient", "status_code": 429,
        })


if __name__ == "__main__":
    unittest.main()
