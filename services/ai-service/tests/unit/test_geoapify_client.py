"""Geoapify adapter contract tests; every HTTP response is mocked."""

from __future__ import annotations

import unittest
import logging
from unittest.mock import patch

import httpx

from core.geoapify_config import load_geoapify_settings
from integrations.geoapify_client import GeoapifyClient, GeoapifyError


class GeoapifyClientTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, response, method, *args, **kwargs):
        requests = []

        def handler(request):
            requests.append(request)
            if isinstance(response, Exception):
                raise response
            return httpx.Response(response[0], json=response[1])

        async with httpx.AsyncClient(
            base_url="https://api.geoapify.com",
            transport=httpx.MockTransport(handler),
        ) as http_client:
            client = GeoapifyClient("test-key", http_client=http_client)
            result = await getattr(client, method)(*args, **kwargs)
        return result, requests

    async def test_forward_address_uses_json_shape_and_normalizes_coordinates(self):
        results, requests = await self._call((200, {"results": [{
            "formatted": "123 Main St, Tempe, AZ", "lat": 33.4, "lon": -111.9,
            "city": "Tempe", "result_type": "building", "place_id": "provider-1",
        }]}), "search_forward", "123 Main St, Tempe", city_place_id="city123")
        self.assertEqual(requests[0].url.path, "/v1/geocode/search")
        self.assertEqual(requests[0].url.params["text"], "123 Main St, Tempe")
        self.assertEqual(requests[0].url.params["format"], "json")
        self.assertEqual(requests[0].url.params["filter"], "place:city123")
        self.assertEqual(requests[0].url.params["limit"], "10")
        self.assertEqual(results[0].lat, 33.4)
        self.assertEqual(results[0].lng, -111.9)
        self.assertEqual(results[0].result_type, "building")
        self.assertEqual(results[0].provider_id, "provider-1")

    async def test_city_lookup_returns_multiple_choices_without_selecting_one(self):
        cities, requests = await self._call((200, {"results": [
            {"formatted": "Phoenix, AZ, USA", "city": "Phoenix", "state": "Arizona",
             "lat": 33.45, "lon": -112.07, "place_id": "phoenix-az"},
            {"formatted": "Phoenix, OR, USA", "city": "Phoenix", "state": "Oregon",
             "lat": 42.27, "lon": -122.82, "place_id": "phoenix-or"},
        ]}), "resolve_cities", "Phoenix", country_code="US")
        self.assertEqual(requests[0].url.params["type"], "city")
        self.assertEqual(requests[0].url.params["filter"], "countrycode:us")
        self.assertEqual([city.place_id for city in cities], ["phoenix-az", "phoenix-or"])

    async def test_forward_venue_uses_pickup_circle_and_normalizes_provider_name(self):
        results, requests = await self._call((200, {"results": [{
            "name": "Tempe Marketplace", "formatted": "2000 East Rio Salado Parkway, Tempe, AZ",
            "lat": 33.43, "lon": -111.90, "result_type": "amenity",
        }]}), "search_forward", "Tempe Marketplace", center=(33.4, -111.9))
        self.assertEqual(requests[0].url.path, "/v1/geocode/search")
        self.assertEqual(requests[0].url.params["filter"], "circle:-111.9,33.4,20000")
        self.assertEqual(requests[0].url.params["bias"], "proximity:-111.9,33.4")
        self.assertEqual(results[0].name, "Tempe Marketplace")

    async def test_forward_explicit_city_takes_precedence_over_pickup_circle(self):
        _, requests = await self._call((200, {"results": []}), "search_forward",
            "Tempe Marketplace", city_place_id="tempe-az", center=(33.4, -111.9))
        self.assertEqual(requests[0].url.params["filter"], "place:tempe-az")
        self.assertNotIn("bias", requests[0].url.params)

    async def test_city_scoped_places_keep_boundary_even_with_pickup_bias(self):
        places, requests = await self._call((200, {"features": [{
            "type": "Feature", "properties": {
                "name": "Olive Garden", "formatted": "Olive Garden, Phoenix, AZ",
                "city": "Phoenix", "lat": 33.45, "lon": -112.07,
                "place_id": "branch-1", "categories": ["catering.restaurant"],
            }, "geometry": {"type": "Point", "coordinates": [-112.07, 33.45]},
        }]}), "search_places", "Olive Garden", "restaurant",
            city_place_id="phoenix-az", center=(33.4, -111.9))
        params = requests[0].url.params
        self.assertEqual(requests[0].url.path, "/v2/places")
        self.assertEqual(params["name"], "Olive Garden")
        self.assertEqual(params["categories"], "catering")
        self.assertEqual(params["filter"], "place:phoenix-az")
        self.assertEqual(params["bias"], "proximity:-111.9,33.4")
        self.assertEqual(places[0].source, "places")
        self.assertEqual(places[0].city, "Phoenix")

    async def test_nearby_places_use_bounded_circle(self):
        places, requests = await self._call((200, {"features": []}),
            "search_places", "Olive Garden", "restaurant", center=(33.4, -111.9))
        self.assertEqual(places, [])
        self.assertEqual(requests[0].url.params["filter"], "circle:-111.9,33.4,20000")
        self.assertEqual(requests[0].url.params["bias"], "proximity:-111.9,33.4")

    async def test_reverse_returns_label_without_replacing_pin_coordinates(self):
        label, requests = await self._call((200, {"results": [{
            "formatted": "100 S Mill Ave, Tempe, AZ", "city": "Tempe",
            "lat": 33.41, "lon": -111.94,
        }]}), "reverse_label", 33.42, -111.95)
        self.assertEqual(requests[0].url.path, "/v1/geocode/reverse")
        self.assertEqual(requests[0].url.params["lat"], "33.42")
        self.assertEqual(requests[0].url.params["lon"], "-111.95")
        self.assertEqual(label.label, "100 S Mill Ave, Tempe, AZ")
        self.assertFalse(hasattr(label, "lat"))

    async def test_empty_reverse_response_is_no_label(self):
        label, _ = await self._call((200, {"results": []}), "reverse_label", 33.4, -111.9)
        self.assertIsNone(label)

    async def test_invalid_individual_result_is_skipped(self):
        places, _ = await self._call((200, {"features": [
            {"properties": {"formatted": "Bad", "lat": 999, "lon": -111.9}},
            {"properties": {"formatted": "Good", "lat": 33.4, "lon": -111.9}},
        ]}), "search_places", "Shop", "shop", center=(33.4, -111.9))
        self.assertEqual([place.label for place in places], ["Good"])

    async def test_malformed_response_is_distinct_from_no_match(self):
        with self.assertRaises(GeoapifyError) as error:
            await self._call((200, {"features": [{"properties": {
                "formatted": "Bad", "lat": "nan", "lon": -111.9,
            }}]}), "search_places", "Shop", "shop", center=(33.4, -111.9))
        self.assertEqual(error.exception.code, "MALFORMED_RESPONSE")

    async def test_rate_limit_and_timeout_are_classified_without_leaking_key(self):
        with self.assertRaises(GeoapifyError) as rate_error:
            await self._call((429, {"message": "quota"}), "search_forward", "Tempe")
        self.assertEqual(rate_error.exception.code, "RATE_LIMITED")
        with self.assertRaises(GeoapifyError) as timeout_error:
            await self._call(httpx.ReadTimeout("secret URL"), "search_forward", "Tempe")
        self.assertEqual(timeout_error.exception.code, "UPSTREAM_UNAVAILABLE")
        self.assertNotIn("secret", str(timeout_error.exception))
        self.assertNotIn("test-key", str(timeout_error.exception))

    async def test_default_httpx_request_log_does_not_contain_api_key(self):
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("httpx")
        old_level = logger.level
        handler = Capture()
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            await self._call((200, {"results": []}), "search_forward", "Tempe")
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
        self.assertFalse(any("test-key" in message for message in records))

    async def test_unconfigured_key_and_invalid_area_fail_before_http(self):
        client = GeoapifyClient("")
        with self.assertRaises(GeoapifyError) as error:
            await client.search_forward("Tempe")
        self.assertEqual(error.exception.code, "NOT_CONFIGURED")
        with self.assertRaises(ValueError):
            await client.search_places("Olive Garden", "restaurant")
        with self.assertRaises(ValueError):
            await client.search_places("Olive Garden", "restaurant", center=(33.4, -111.9), radius_m=100_000)

    async def test_environment_overrides_bound_requests(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"features": []})

        with patch.dict("os.environ", {
            "GEOAPIFY_API_KEY": "example-key",
            "GEOAPIFY_BASE_URL": "https://geoapify.test",
            "GEOAPIFY_TIMEOUT_SECONDS": "4.5",
            "GEOAPIFY_NEARBY_RADIUS_M": "12000",
            "GEOAPIFY_RESULT_LIMIT": "3",
        }):
            async with httpx.AsyncClient(
                base_url="https://api.geoapify.com",
                transport=httpx.MockTransport(handler),
            ) as http_client:
                client = GeoapifyClient(http_client=http_client)
                self.assertEqual(client.settings.timeout_seconds, 4.5)
                await client.search_places(
                    "Olive Garden", "restaurant", center=(33.4, -111.9)
                )
        self.assertEqual(requests[0].url.params["apiKey"], "example-key")
        self.assertEqual(requests[0].url.host, "geoapify.test")
        self.assertEqual(requests[0].url.params["filter"], "circle:-111.9,33.4,12000")
        self.assertEqual(requests[0].url.params["limit"], "3")

    def test_invalid_environment_values_use_safe_defaults(self):
        with patch.dict("os.environ", {
            "GEOAPIFY_API_KEY": "",
            "GEOAPIFY_BASE_URL": "http://insecure.example",
            "GEOAPIFY_TIMEOUT_SECONDS": "inf",
            "GEOAPIFY_NEARBY_RADIUS_M": "1000000",
            "GEOAPIFY_RESULT_LIMIT": "0",
        }):
            settings = load_geoapify_settings()
        self.assertEqual(settings.timeout_seconds, 8.0)
        self.assertEqual(settings.base_url, "https://api.geoapify.com")
        self.assertEqual(settings.nearby_radius_m, 20_000)
        self.assertEqual(settings.result_limit, 10)
        self.assertNotIn("api_key", repr(settings))


if __name__ == "__main__":
    unittest.main()
