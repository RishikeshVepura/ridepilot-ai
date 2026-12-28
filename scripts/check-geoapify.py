"""Capture one live Geoapify case, then replay it through the existing adapter."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
import logging
import math
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/ai-service"))
sys.path.insert(0, str(ROOT / "services/ai-service/tests"))

import httpx
from dotenv import load_dotenv
from core.geoapify_config import GeoapifySettings, load_geoapify_settings
from integrations.geoapify_client import GeoapifyClient, GeoapifyError
from support.geoapify_recordings import RecordingError, RecordingTransport


async def check(args):
    # Load runtime configuration without printing it; exported variables win.
    load_dotenv(ROOT / ".env", override=False)
    address = os.getenv("GEOAPIFY_CHECK_ADDRESS", "").strip()
    if args.case == "tempe-address" and not address:
        raise RecordingError("Set GEOAPIFY_CHECK_ADDRESS in your local configuration before running the address case.")
    city = os.getenv("GEOAPIFY_CHECK_CITY", "").strip()
    if args.case in {"city-lookup", "olive-garden-phoenix"} and not city:
        raise RecordingError("Set GEOAPIFY_CHECK_CITY before running city lookup.")
    if args.case == "reverse-geocoding":
        try:
            lat = float(os.environ["GEOAPIFY_CHECK_LAT"])
            lng = float(os.environ["GEOAPIFY_CHECK_LNG"])
            if not math.isfinite(lat) or not math.isfinite(lng) or not -90 <= lat <= 90 or not -180 <= lng <= 180:
                raise ValueError()
        except (KeyError, ValueError):
            raise RecordingError("Set valid GEOAPIFY_CHECK_LAT and GEOAPIFY_CHECK_LNG coordinates.") from None
    configured = load_geoapify_settings()
    settings = GeoapifySettings(
        api_key=configured.api_key if args.capture else "offline-replay",
        base_url="https://api.geoapify.com",
        timeout_seconds=configured.timeout_seconds,
        nearby_radius_m=20_000,
        result_limit=10,
    )
    if args.case == "olive-garden-phoenix":
        # City resolution must use the previous recording, even during capture.
        # A missing city recording must never spend the Places request budget.
        city_transport = RecordingTransport(ROOT / ".local/geoapify-captures")
        async with httpx.AsyncClient(transport=city_transport) as city_http:
            cities = await GeoapifyClient("offline-replay", http_client=city_http).resolve_cities(city, limit=3)
        if len(cities) != 1 or cities[0].city.casefold() != "phoenix" or cities[0].state != "Arizona":
            raise RecordingError("The saved city lookup must resolve uniquely to Phoenix, Arizona.")
        city_place_id = cities[0].place_id
        print(f"City boundary reused offline: {cities[0].label}")
    transport = RecordingTransport(
        ROOT / ".local/geoapify-captures", capture=args.capture,
        refresh=args.refresh, max_live_calls=args.max_live_calls,
    )
    async with httpx.AsyncClient(
        transport=transport, timeout=settings.timeout_seconds, follow_redirects=False,
    ) as http:
        client = GeoapifyClient(settings=settings, http_client=http)
        try:
            if args.case == "tempe-address":
                candidates = await client.search_forward(
                    address, limit=3,
                )
            elif args.case == "city-lookup":
                candidates = await client.resolve_cities(city, limit=3)
            elif args.case == "reverse-geocoding":
                label = await client.reverse_label(lat, lng)
                candidates = [label] if label else []
            elif args.case == "olive-garden-phoenix":
                candidates = await client.search_places(
                    "Olive Garden", "restaurant", city_place_id=city_place_id, limit=10,
                )
            else:
                candidates = await client.search_places(
                    "Olive Garden", "restaurant", center=(33.4, -111.9),
                    radius_m=20_000, limit=10,
                )
        finally:
            print(f"Live calls: {transport.live_calls}; replayed responses: {transport.cache_hits}")
            if transport.last_path:
                print(f"Recording: {transport.last_path.relative_to(ROOT)}")
    print(json.dumps({"case": args.case, "candidates": [asdict(item) for item in candidates]}, indent=2))
    print("Review returned addresses and coordinates manually before judging live coverage.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=[
        "olive-garden-tempe", "olive-garden-phoenix", "tempe-address", "city-lookup", "reverse-geocoding",
    ], required=True)
    parser.add_argument("--capture", action="store_true", help="Permit a live request if the recording is missing")
    parser.add_argument("--refresh", action="store_true", help="Replace the matching recording; requires --capture")
    parser.add_argument("--max-live-calls", type=int, default=1)
    args = parser.parse_args()
    if args.refresh and not args.capture:
        parser.error("--refresh requires --capture")
    if args.max_live_calls < 1:
        parser.error("--max-live-calls must be positive")
    if sys.prefix == sys.base_prefix:
        parser.error("Run this command with the project .venv/bin/python")
    # Disable HTTP debug output which can include credentials in request URLs.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    try:
        asyncio.run(check(args))
    except GeoapifyError as error:
        print(f"Geoapify returned {error.code}. Inspect the saved recording; no retry was made.", file=sys.stderr)
        return 1
    except (RecordingError, OSError) as error:
        message = str(error) if isinstance(error, RecordingError) else "Could not read or write the local recording."
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
