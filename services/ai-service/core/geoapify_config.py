"""Validated server-side Geoapify configuration."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

GEOAPIFY_API_KEY_ENV = "GEOAPIFY_API_KEY"
GEOAPIFY_BASE_URL_ENV = "GEOAPIFY_BASE_URL"
GEOAPIFY_TIMEOUT_SECONDS_ENV = "GEOAPIFY_TIMEOUT_SECONDS"
GEOAPIFY_NEARBY_RADIUS_M_ENV = "GEOAPIFY_NEARBY_RADIUS_M"
GEOAPIFY_RESULT_LIMIT_ENV = "GEOAPIFY_RESULT_LIMIT"

DEFAULT_BASE_URL = "https://api.geoapify.com"
DEFAULT_TIMEOUT_SECONDS = 8.0
DEFAULT_NEARBY_RADIUS_M = 20_000
DEFAULT_RESULT_LIMIT = 10
MAX_TIMEOUT_SECONDS = 30.0
MIN_NEARBY_RADIUS_M = 1_000
MAX_NEARBY_RADIUS_M = 50_000
MAX_RESULT_LIMIT = 10


@dataclass(frozen=True)
class GeoapifySettings:
    api_key: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    nearby_radius_m: int = DEFAULT_NEARBY_RADIUS_M
    result_limit: int = DEFAULT_RESULT_LIMIT


def _bounded_float(name: str, default: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if math.isfinite(value) and 0 < value <= maximum else default


def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if minimum <= value <= maximum else default


def _base_url() -> str:
    raw = os.getenv(GEOAPIFY_BASE_URL_ENV, DEFAULT_BASE_URL).strip()
    try:
        parsed = urlsplit(raw)
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment
        ):
            return DEFAULT_BASE_URL
        # Accessing port also validates malformed port values.
        parsed.port
    except ValueError:
        return DEFAULT_BASE_URL
    return raw.rstrip("/")


def load_geoapify_settings() -> GeoapifySettings:
    return GeoapifySettings(
        api_key=os.getenv(GEOAPIFY_API_KEY_ENV, "").strip(),
        base_url=_base_url(),
        timeout_seconds=_bounded_float(
            GEOAPIFY_TIMEOUT_SECONDS_ENV, DEFAULT_TIMEOUT_SECONDS,
            MAX_TIMEOUT_SECONDS,
        ),
        nearby_radius_m=_bounded_int(
            GEOAPIFY_NEARBY_RADIUS_M_ENV, DEFAULT_NEARBY_RADIUS_M,
            MIN_NEARBY_RADIUS_M, MAX_NEARBY_RADIUS_M,
        ),
        result_limit=_bounded_int(
            GEOAPIFY_RESULT_LIMIT_ENV, DEFAULT_RESULT_LIMIT,
            1, MAX_RESULT_LIMIT,
        ),
    )
