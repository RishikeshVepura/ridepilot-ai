"""Capture/replay contract tests with mocked HTTP and temporary recordings."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support.geoapify_recordings import RecordingError, RecordingTransport
from integrations.geoapify_client import GeoapifyClient

BASE = "https://api.geoapify.com"


class RecordingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def transport(self, **kwargs):
        return RecordingTransport(self.directory, **kwargs)

    async def test_capture_once_then_adapter_replays_without_key_or_network(self):
        requests = []
        def upstream(request):
            requests.append(request)
            return httpx.Response(200, json={"features": [{"properties": {
                "formatted": "Olive Garden, Tempe", "lat": 33.45, "lon": -111.9,
                "city": "Tempe", "place_id": "branch1", "result_type": "amenity",
            }}]})
        transport = self.transport(capture=True, upstream=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=transport) as http:
            adapter = GeoapifyClient("secret-key", http_client=http)
            first = await adapter.search_places("Olive Garden", "restaurant", center=(33.4, -111.9))
            second = await adapter.search_places("Olive Garden", "restaurant", center=(33.4, -111.9))
        self.assertEqual(first, second)
        self.assertEqual(len(requests), 1)
        self.assertEqual(transport.live_calls, 1)
        self.assertEqual(transport.cache_hits, 1)
        recording = next(self.directory.glob("*.json")).read_text()
        self.assertNotIn("secret-key", recording)
        self.assertNotIn("apiKey", recording)
        async with httpx.AsyncClient(transport=self.transport()) as http:
            replay = await GeoapifyClient("offline-replay", http_client=http).search_places(
                "Olive Garden", "restaurant", center=(33.4, -111.9))
        self.assertEqual(replay, first)

    async def test_miss_and_parameter_changes_never_use_network_in_replay(self):
        async with httpx.AsyncClient(transport=self.transport()) as http:
            with self.assertRaisesRegex(RecordingError, "No matching"):
                await http.get(BASE + "/v2/places", params={"name": "missing"})
        self.assertFalse(list(self.directory.iterdir()))

    async def test_budget_counts_failed_calls_and_caches_error_without_key(self):
        calls = []
        def failure(request):
            calls.append(request)
            return httpx.Response(401, json={"apiKey": "secret-key", "message": "Invalid secret-key"})
        transport = self.transport(capture=True, upstream=httpx.MockTransport(failure))
        async with httpx.AsyncClient(transport=transport) as http:
            response = await http.get(BASE + "/v2/places?apiKey=secret-key&name=one")
            self.assertEqual(response.status_code, 401)
            with self.assertRaisesRegex(RecordingError, "budget"):
                await http.get(BASE + "/v2/places?apiKey=secret-key&name=two")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("secret-key", next(self.directory.glob("*.json")).read_text())

    async def test_query_identity_includes_scope_and_limit_and_ignores_key_order(self):
        calls = []
        def result(request):
            calls.append(request)
            return httpx.Response(200, json={"features": []})
        transport = self.transport(capture=True, max_live_calls=3, upstream=httpx.MockTransport(result))
        async with httpx.AsyncClient(transport=transport) as http:
            await http.get(BASE + "/v2/places?apiKey=secret&name=A&limit=10&filter=circle:1,2,3")
            await http.get(BASE + "/v2/places?filter=circle:1,2,3&limit=10&name=A&apiKey=different")
            await http.get(BASE + "/v2/places?apiKey=secret&name=A&limit=5&filter=circle:1,2,3")
            await http.get(BASE + "/v2/places?apiKey=secret&name=A&limit=10&filter=circle:4,2,3")
        self.assertEqual(len(calls), 3)

    async def test_refresh_requires_opt_in_and_replaces_matching_recording(self):
        with self.assertRaises(RecordingError):
            self.transport(refresh=True)
        for value, refresh in [(1, False), (2, True)]:
            transport = self.transport(capture=True, refresh=refresh,
                upstream=httpx.MockTransport(lambda r: httpx.Response(200, json={"value": value})))
            async with httpx.AsyncClient(transport=transport) as http:
                await http.get(BASE + "/v2/places?apiKey=secret")
        self.assertEqual(json.loads(next(self.directory.glob("*.json")).read_text())["body"], {"value": 2})

    async def test_transport_failure_does_not_retry_and_redacts_exception(self):
        def fail(request):
            raise httpx.ConnectError("secret-key in original error", request=request)
        transport = self.transport(capture=True, upstream=httpx.MockTransport(fail))
        async with httpx.AsyncClient(transport=transport) as http:
            with self.assertRaisesRegex(RecordingError, "Capture failed") as caught:
                await http.get(BASE + "/v2/places?apiKey=secret-key")
        self.assertNotIn("secret-key", str(caught.exception))
        self.assertIn("ConnectError", str(caught.exception))
        self.assertEqual(transport.live_calls, 1)
        self.assertFalse(list(self.directory.iterdir()))

    async def test_diagnostics_redact_encoded_keys_and_keep_tls_cause(self):
        def fail(request):
            try:
                raise OSError("certificate verify failed")
            except OSError as cause:
                raise httpx.ConnectError(
                    "Failed https://api.geoapify.com/v2/places?apiKey=a%2Bb a+b a%2Bb",
                    request=request,
                ) from cause
        transport = self.transport(capture=True, upstream=httpx.MockTransport(fail))
        async with httpx.AsyncClient(transport=transport) as http:
            with self.assertRaises(RecordingError) as caught:
                await http.get(BASE + "/v2/places", params={"apiKey": "a+b"})
        message = str(caught.exception)
        self.assertIn("certificate verify failed", message)
        self.assertIn("ConnectError", message)
        self.assertNotIn("a+b", message)
        self.assertNotIn("a%2Bb", message)
        self.assertNotIn("https://", message)

    async def test_unexpected_host_and_missing_capture_key_are_rejected(self):
        async with httpx.AsyncClient(transport=self.transport(capture=True)) as http:
            with self.assertRaisesRegex(RecordingError, "official"):
                await http.get("https://example.com/v2/places?apiKey=secret")
            with self.assertRaisesRegex(RecordingError, "requires GEOAPIFY_API_KEY"):
                await http.get(BASE + "/v2/places")
