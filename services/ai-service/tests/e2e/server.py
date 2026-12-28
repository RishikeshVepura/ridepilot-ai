"""Test-only AI entry point with scripted model and HTTP boundary fixtures."""
import asyncio
import json
import os
import socket
from types import SimpleNamespace as NS

import httpx
from fastapi import FastAPI
from api.chat_routes import router as chat_router
from api.trip_location_routes import router as location_router
from api.dependencies import _chat_service
import agent.loop as loop_module

journal = os.environ["L8_JOURNAL"]


def record(kind, data):
    with open(journal, "a") as output:
        output.write(json.dumps({"kind": kind, **data}) + "\n")


original_send = httpx.AsyncClient.send
replay_transport = None
if os.getenv("L8_REPLAY_CAPTURES") == "1":
    from support.captured_geoapify import CAPTURES, CapturedGeoapifyClient
    from support.geoapify_recordings import RecordingTransport
    replay_transport = RecordingTransport(CAPTURES)
    _chat_service.location_service.provider = CapturedGeoapifyClient("offline-replay")


async def guarded_send(client, request, **kwargs):
    url = request.url
    if str(url).startswith(os.environ["QUOTE_SERVICE_URL"] + "/"):
        return await original_send(client, request, **kwargs)
    if url.host != "api.geoapify.com":
        raise AssertionError(f"Unexpected external HTTP request to {url.host}")
    params = dict(url.params)
    params.pop("apiKey", None)
    record("geoapify", {"path": url.path, "params": params})
    if replay_transport is not None:
        response = await replay_transport.handle_async_request(request)
        assert replay_transport.live_calls == 0
        return response
    city = "Phoenix" if "Phoenix" in params.get("text", "") or "Phoenix" in params.get("filter", "") else "Tempe"
    item = {"formatted": f"123 Main St, {city}, Arizona", "lat": 33.40123456789,
            "lon": -111.90012345678, "city": city, "state": "Arizona",
            "country": "United States", "result_type": "building", "place_id": city}
    if params.get("type") == "city":
        item.update(formatted=f"{city}, Arizona", result_type="city")
    if url.path == "/v2/places":
        return httpx.Response(200, request=request, json={"features": [
            {"properties": {**item, "formatted": f"Olive Garden {city} branch {index}",
                            "lat": 33.45 + index * .001, "lon": -112.0,
                            "result_type": "amenity"}} for index in (1, 2)]})
    return httpx.Response(200, request=request, json={"results": [item]})


httpx.AsyncClient.send = guarded_send
original_connect = socket.socket.connect


def local_connect(sock, address):
    if isinstance(address, tuple) and address[0] not in {"127.0.0.1", "::1", "localhost"}:
        raise AssertionError(f"External connection forbidden: {address[0]}")
    return original_connect(sock, address)


socket.socket.connect = local_connect
scripts = asyncio.Queue()


async def model(settings, messages, schemas, **kwargs):
    step = await asyncio.wait_for(scripts.get(), 5)
    record("model", {"step": step})
    async def stream():
        if step.get("pause"):
            pause_started.set()
            await asyncio.wait_for(pause_release.wait(), 20)
        await asyncio.sleep(step.get("delay", 0))
        calls = [NS(index=0, id="call_" + str(id(step)),
                    function=NS(name=step["tool"], arguments=json.dumps(step.get("args", {}))))] if "tool" in step else None
        yield NS(choices=[NS(delta=NS(content=step.get("text"), tool_calls=calls))])
    return stream()


# Replace the transport default while preserving the actual AgentLoop class.
defaults = dict(loop_module.AgentLoop.__init__.__kwdefaults__)
defaults["create_stream"] = model
loop_module.AgentLoop.__init__.__kwdefaults__ = defaults
app = FastAPI()
app.include_router(chat_router)
app.include_router(location_router)
# Match production CORS for the local browser test.
from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.post("/test/script")
async def set_script(steps: list[dict]):
    assert scripts.empty(), "previous model script was not consumed"
    for step in steps:
        scripts.put_nowait(step)
    return {"queued": len(steps)}


@app.get("/test/health")
async def health():
    return {"pending": scripts.qsize()}

pause_started = asyncio.Event()
pause_release = asyncio.Event()


@app.get("/test/pause")
async def paused():
    return {"started": pause_started.is_set()}


@app.post("/test/release")
async def release():
    pause_release.set()
    return {"released": True}
