"""Geoapify HTTP adapter. It returns choices, never a selected ride point.

Provider IDs and categories stay inside the backend. A caller may provide an
``httpx.AsyncClient`` (including a MockTransport client in tests); otherwise a
short-lived client is created for each request.
"""

from __future__ import annotations

import math
import logging
import re
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from core.geoapify_config import (
    MAX_NEARBY_RADIUS_M,
    MAX_RESULT_LIMIT,
    MIN_NEARBY_RADIUS_M,
    GeoapifySettings,
    load_geoapify_settings,
)

KIND_CATEGORIES = {"restaurant": "catering", "shop": "commercial"}


class _GeoapifyHttpLogFilter(logging.Filter):
    """Suppress httpx's default INFO line, which includes the key-bearing URL."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not isinstance(record.args, tuple):
            return True
        return not any(
            isinstance(arg, httpx.URL) and "apiKey" in arg.params
            for arg in record.args
        )


logging.getLogger("httpx").addFilter(_GeoapifyHttpLogFilter())

ErrorCode = Literal[
    "NOT_CONFIGURED", "RATE_LIMITED", "UPSTREAM_UNAVAILABLE", "MALFORMED_RESPONSE"
]


class GeoapifyError(Exception):
    """A safe provider failure classification without request URLs or keys."""

    def __init__(self, code: ErrorCode) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class GeoapifyPlace:
    label: str
    lat: float
    lng: float
    city: str | None
    state: str | None
    country: str | None
    result_type: str
    provider_id: str | None
    source: Literal["geocoding", "places"]
    name: str | None = None


@dataclass(frozen=True)
class GeoapifyCity:
    label: str
    city: str
    state: str | None
    country: str | None
    lat: float
    lng: float
    place_id: str


@dataclass(frozen=True)
class GeoapifyReverseLabel:
    label: str
    city: str | None
    state: str | None
    country: str | None


def _required_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _optional_text(value: Any) -> str | None:
    return _required_text(value) or None


def _coordinate(value: Any, *, latitude: bool) -> float:
    if isinstance(value, bool):
        raise ValueError("boolean is not a coordinate")
    coordinate = float(value)
    bound = 90 if latitude else 180
    if not math.isfinite(coordinate) or not -bound <= coordinate <= bound:
        raise ValueError("coordinate is outside its valid range")
    return coordinate


def _limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_RESULT_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_RESULT_LIMIT}")
    return value


def _place_id(value: str) -> str:
    value = _required_text(value)
    if not value or len(value) > 2048 or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("invalid Geoapify place ID")
    return value


def _circle_filter(lat: float, lng: float, radius_m: int) -> str:
    if (
        isinstance(radius_m, bool) or not isinstance(radius_m, int)
        or not MIN_NEARBY_RADIUS_M <= radius_m <= MAX_NEARBY_RADIUS_M
    ):
        raise ValueError(
            f"radius must be between {MIN_NEARBY_RADIUS_M} and "
            f"{MAX_NEARBY_RADIUS_M} metres"
        )
    return f"circle:{lng},{lat},{radius_m}"


def _results(data: Any, key: str) -> list[Any]:
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise GeoapifyError("MALFORMED_RESPONSE")
    return data[key]


def _place_from_properties(properties: Any, source: Literal["geocoding", "places"]) -> GeoapifyPlace:
    if not isinstance(properties, dict):
        raise ValueError("properties are missing")
    label = _required_text(properties.get("formatted"))
    if not label:
        raise ValueError("formatted label is missing")
    lat = _coordinate(properties.get("lat"), latitude=True)
    lng = _coordinate(properties.get("lon"), latitude=False)
    return GeoapifyPlace(
        label=label,
        lat=lat,
        lng=lng,
        city=_optional_text(properties.get("city")),
        state=_optional_text(properties.get("state")),
        country=_optional_text(properties.get("country")),
        result_type=_optional_text(properties.get("result_type")) or (
            "place" if source == "places" else "unknown"
        ),
        provider_id=_optional_text(properties.get("place_id")),
        source=source,
        name=_optional_text(properties.get("name")),
    )


def _normalized_places(
    data: Any, key: str, source: Literal["geocoding", "places"], limit: int,
) -> list[GeoapifyPlace]:
    items = _results(data, key)
    normalized: list[GeoapifyPlace] = []
    for item in items[:limit]:
        try:
            properties = item.get("properties") if source == "places" else item
            normalized.append(_place_from_properties(properties, source))
        except (AttributeError, TypeError, ValueError):
            continue
    if items and not normalized:
        raise GeoapifyError("MALFORMED_RESPONSE")
    return normalized


class GeoapifyClient:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        settings: GeoapifySettings | None = None,
    ) -> None:
        self.settings = settings or load_geoapify_settings()
        # Explicit empty string means no key; an omitted argument uses settings.
        self.api_key = self.settings.api_key if api_key is None else api_key.strip()
        self.http_client = http_client

    async def _get(self, path: str, params: dict[str, Any]) -> Any:
        if not self.api_key:
            raise GeoapifyError("NOT_CONFIGURED")
        request_params = {**params, "apiKey": self.api_key}
        try:
            if self.http_client is None:
                async with httpx.AsyncClient(
                    timeout=self.settings.timeout_seconds
                ) as client:
                    response = await client.get(
                        f"{self.settings.base_url}{path}", params=request_params
                    )
            else:
                response = await self.http_client.get(
                    f"{self.settings.base_url}{path}", params=request_params
                )
        except httpx.RequestError:
            # httpx exception strings may contain the URL and API key.
            raise GeoapifyError("UPSTREAM_UNAVAILABLE") from None
        if response.status_code == 429:
            raise GeoapifyError("RATE_LIMITED")
        if response.status_code >= 400:
            raise GeoapifyError("UPSTREAM_UNAVAILABLE")
        try:
            return response.json()
        except ValueError:
            raise GeoapifyError("MALFORMED_RESPONSE") from None

    async def search_forward(
        self,
        text: str,
        *,
        city_place_id: str | None = None,
        center: tuple[float, float] | None = None,
        radius_m: int | None = None,
        limit: int | None = None,
    ) -> list[GeoapifyPlace]:
        """Geocode a complete address or a place with unknown category."""
        query = _required_text(text)
        if not query:
            raise ValueError("search text is required")
        effective_limit = _limit(self.settings.result_limit if limit is None else limit)
        params: dict[str, Any] = {"text": query, "format": "json", "limit": effective_limit}
        if city_place_id is not None:
            params["filter"] = f"place:{_place_id(city_place_id)}"
        elif center is not None:
            lat = _coordinate(center[0], latitude=True)
            lng = _coordinate(center[1], latitude=False)
            radius = self.settings.nearby_radius_m if radius_m is None else radius_m
            params["filter"] = _circle_filter(lat, lng, radius)
            params["bias"] = f"proximity:{lng},{lat}"
        return _normalized_places(
            await self._get("/v1/geocode/search", params), "results", "geocoding",
            effective_limit,
        )

    async def resolve_cities(
        self, text: str, *, country_code: str | None = None,
        limit: int | None = None,
    ) -> list[GeoapifyCity]:
        """Return city choices; the caller must resolve ambiguous names."""
        query = _required_text(text)
        if not query:
            raise ValueError("city name is required")
        effective_limit = _limit(self.settings.result_limit if limit is None else limit)
        params: dict[str, Any] = {
            "text": query, "type": "city", "format": "json", "limit": effective_limit
        }
        if country_code is not None:
            code = country_code.strip().lower()
            if not re.fullmatch(r"[a-z]{2}", code):
                raise ValueError("country code must be two letters")
            params["filter"] = f"countrycode:{code}"
        items = _results(await self._get("/v1/geocode/search", params), "results")
        cities: list[GeoapifyCity] = []
        for item in items[:effective_limit]:
            try:
                place = _place_from_properties(item, "geocoding")
                city = _required_text(item.get("city"))
                place_id = _place_id(item.get("place_id"))
                if not city:
                    continue
                cities.append(GeoapifyCity(
                    label=place.label, city=city, state=place.state,
                    country=place.country, lat=place.lat, lng=place.lng,
                    place_id=place_id,
                ))
            except (AttributeError, TypeError, ValueError):
                continue
        if items and not cities:
            raise GeoapifyError("MALFORMED_RESPONSE")
        return cities

    async def search_places(
        self,
        name: str,
        kind: Literal["restaurant", "shop"],
        *,
        city_place_id: str | None = None,
        center: tuple[float, float] | None = None,
        radius_m: int | None = None,
        limit: int | None = None,
    ) -> list[GeoapifyPlace]:
        """Search a city boundary or bounded circle, with optional proximity ordering."""
        query = _required_text(name)
        if not query:
            raise ValueError("place name is required")
        if kind not in KIND_CATEGORIES:
            raise ValueError("unsupported semantic place kind")
        if city_place_id is None and center is None:
            raise ValueError("a city boundary or center is required")
        effective_limit = _limit(self.settings.result_limit if limit is None else limit)
        radius_m = self.settings.nearby_radius_m if radius_m is None else radius_m
        params: dict[str, Any] = {
            "name": query, "categories": KIND_CATEGORIES[kind], "limit": effective_limit
        }
        if center is not None:
            lat = _coordinate(center[0], latitude=True)
            lng = _coordinate(center[1], latitude=False)
            params["bias"] = f"proximity:{lng},{lat}"
        if city_place_id is not None:
            params["filter"] = f"place:{_place_id(city_place_id)}"
        else:
            params["filter"] = _circle_filter(lat, lng, radius_m)
        return _normalized_places(
            await self._get("/v2/places", params), "features", "places",
            effective_limit,
        )

    async def reverse_label(self, lat: float, lng: float) -> GeoapifyReverseLabel | None:
        """Suggest a label only. The submitted pin coordinates stay authoritative."""
        lat = _coordinate(lat, latitude=True)
        lng = _coordinate(lng, latitude=False)
        items = _results(await self._get("/v1/geocode/reverse", {
            "lat": lat, "lon": lng, "format": "json", "limit": 1,
        }), "results")
        if not items:
            return None
        first = items[0]
        if not isinstance(first, dict) or not _required_text(first.get("formatted")):
            raise GeoapifyError("MALFORMED_RESPONSE")
        return GeoapifyReverseLabel(
            label=first["formatted"].strip(), city=_optional_text(first.get("city")),
            state=_optional_text(first.get("state")),
            country=_optional_text(first.get("country")),
        )
