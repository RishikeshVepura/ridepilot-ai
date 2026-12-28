"""Incoming UI turns and Gemini serialization, without live provider requests."""

import json
import os
import unittest
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

# LiteLLM otherwise may fetch its model capability/cost map on import.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

from agent.messages import build_messages
from schemas.chat_schemas import ChatMessageOut, ConversationContext


class AgentMessageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session_id = uuid.uuid4()
        self.context = ConversationContext(
            chat_session_id=self.session_id, user_id="rider", status="ACTIVE",
            messages=[self.message("user", "Tempe"),
                      self.message("assistant", "Choose a pickup.")],
        )
        self.state = "[Current ride state] Pickup: SELECTED. Drop-off: MISSING."

    def message(self, role, content):
        return ChatMessageOut(
            id=uuid.uuid4(), chat_session_id=self.session_id, role=role,
            content=content, created_at=datetime.now(timezone.utc),
        )

    def test_ui_action_is_incoming_data_and_ride_state_remains_system(self):
        for event in (
            "The rider selected a pickup candidate in the browser.",
            "The rider confirmed pickup and drop-off in the browser.",
            "A saved UI action requires a follow-up.",
        ):
            with self.subTest(event=event):
                before = self.context.model_dump()
                messages = build_messages(self.context, None, self.state, event)
                self.assertEqual(messages[-1]["role"], "user")
                self.assertIn("[UI action recorded by the backend", messages[-1]["content"])
                self.assertIn(event, messages[-1]["content"])
                self.assertEqual(messages[-2], {"role": "system", "content": self.state})
                self.assertEqual(self.context.model_dump(), before)
                self.assertEqual(sum(event in m["content"] for m in messages), 1)

    def test_normal_chat_is_appended_once_and_not_labelled_as_ui(self):
        messages = build_messages(self.context, "The first one", self.state)
        self.assertEqual(messages[-1], {"role": "user", "content": "The first one"})
        self.assertEqual(sum(m["content"] == "The first one" for m in messages), 1)
        self.assertFalse(any("[UI action recorded" in m["content"] for m in messages))

    def test_ui_event_does_not_replace_a_real_chat_message(self):
        messages = build_messages(self.context, "Actually change the pickup", self.state,
                                  "A pickup selection was saved.")
        self.assertEqual(messages[-1], {"role": "user", "content": "Actually change the pickup"})
        self.assertIn("[UI action recorded", messages[-2]["content"])

    async def test_gemini_request_ends_with_user_after_system_separation(self):
        from litellm.llms.vertex_ai.gemini.transformation import _transform_request_body

        messages = build_messages(self.context, None, self.state,
                                  "The rider selected the pickup candidate in the browser.")
        original = deepcopy(messages)
        for supports_system in (True, False):
            with self.subTest(separate_system_instructions=supports_system):
                # The offline model catalog may not contain the deployed model.
                # Stub capability metadata, but use the real Gemini serializer.
                with patch("litellm.llms.vertex_ai.gemini.transformation.get_supports_system_message",
                           return_value=supports_system):
                    body = _transform_request_body(
                        messages=deepcopy(messages), model="gemini-3.5-flash-lite",
                        optional_params={}, custom_llm_provider="gemini",
                        litellm_params={}, cached_content=None,
                    )

                def provider(request):
                    payload = json.loads(request.content)
                    self.assertEqual(payload["contents"][-1]["role"], "user")
                    self.assertIn("UI action recorded", json.dumps(payload["contents"][-1]))
                    if supports_system:
                        self.assertIn(self.state, json.dumps(payload["system_instruction"]))
                        self.assertNotIn(self.state, json.dumps(payload["contents"]))
                    return httpx.Response(200, json={"candidates": [{
                        "content": {"role": "model", "parts": [{"text": "Pickup saved."}]},
                    }]})

                async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
                    response = await client.post("https://mock-gemini.invalid/generateContent", json=body)
                self.assertEqual(response.status_code, 200)
        self.assertEqual(messages, original)

    def test_old_system_only_action_reproduces_model_ending_request(self):
        from litellm.llms.vertex_ai.gemini.transformation import _transform_request_body

        messages = build_messages(self.context, None, self.state)
        messages.append({"role": "system", "content": "A pickup candidate was selected."})
        with patch("litellm.llms.vertex_ai.gemini.transformation.get_supports_system_message",
                   return_value=True):
            body = _transform_request_body(
                messages=messages, model="gemini-3.5-flash-lite", optional_params={},
                custom_llm_provider="gemini", litellm_params={}, cached_content=None,
            )
        self.assertEqual(body["contents"][-1]["role"], "model")


if __name__ == "__main__":
    unittest.main()
