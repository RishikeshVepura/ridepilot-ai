"""Replay-only provider for scenarios matching the captured validation queries."""
from pathlib import Path

import httpx

from integrations.geoapify_client import GeoapifyClient
from support.geoapify_recordings import RecordingTransport

CAPTURES = Path(__file__).resolve().parents[4] / ".local/geoapify-captures"


class CapturedGeoapifyClient(GeoapifyClient):
    """Pin per-operation result limits to those used in the saved requests."""

    async def search_forward(self, text, **kwargs):
        return await super().search_forward(text, **{**kwargs, "limit": 3})

    async def resolve_cities(self, text, **kwargs):
        return await super().resolve_cities(text, **{**kwargs, "limit": 3})


def replay_provider():
    transport = RecordingTransport(CAPTURES)
    http = httpx.AsyncClient(transport=transport)
    return CapturedGeoapifyClient("offline-replay", http_client=http), http


async def preflight():
    provider, http = replay_provider()
    async with http:
        await provider.search_forward("699 S Mill Ave, Tempe, AZ, USA")
        cities = await provider.resolve_cities("Phoenix, Arizona, USA")
        assert len(cities) == 1
        await provider.search_places("Olive Garden", "restaurant", city_place_id=cities[0].place_id)
        await provider.reverse_label(33.4233767, -111.9397847)
