"""Test-only Quote Service entry point with provider HTTP fixtures."""
import asyncio
import json
import os
import socket
import httpx
from fastapi import FastAPI
from api.quote_routes import router

original = httpx.AsyncClient.send


async def guarded_send(client, request, **kwargs):
    if request.url.host != "mock-providers":
        raise AssertionError("Unexpected external HTTP request")
    with open(os.environ["L8_JOURNAL"], "a") as output:
        output.write(json.dumps({"kind": "provider", "params": dict(request.url.params)}) + "\n")
    return httpx.Response(200, request=request, json={"quotes": [
        {"ride_type": "standard", "price": 18.25, "currency": "USD",
         "pickup_eta_minutes": 4, "trip_duration_minutes": 12, "available": True}
    ]})


httpx.AsyncClient.send = guarded_send
original_connect = socket.socket.connect


def local_connect(sock, address):
    if isinstance(address, tuple) and address[0] not in {"127.0.0.1", "::1", "localhost"}:
        raise AssertionError("External connection forbidden")
    return original_connect(sock, address)


socket.socket.connect = local_connect
app = FastAPI()
app.include_router(router)

# Allow the browser test to edit the draft while a successful quote response
# is held in transit between the services.
delay_next_create = False
response_held = asyncio.Event()
response_release = asyncio.Event()


@app.post("/test/delay-create")
async def delay_create():
    global delay_next_create
    delay_next_create = True
    return {"armed": True}


@app.middleware("http")
async def hold_create_response(request, call_next):
    global delay_next_create
    hold = delay_next_create and request.url.path == "/quotes/sessions" and request.method == "POST"
    if hold:
        delay_next_create = False
    response = await call_next(request)
    if hold:
        response_held.set()
        await asyncio.wait_for(response_release.wait(), 20)
    return response


@app.get("/test/held")
async def held():
    return {"held": response_held.is_set()}


@app.post("/test/release")
async def release_response():
    response_release.set()
    return {"released": True}
