"""Local Geoapify HTTP recordings for manual validation and offline replay."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, quote_plus

import httpx

FORMAT_VERSION = 1
SECRET_NAMES = {"apikey", "api_key", "authorization", "x-api-key", "access_token"}


class RecordingError(RuntimeError):
    """A safe error message suitable for the manual runner."""


def request_identity(request: httpx.Request) -> dict:
    if (
        request.method != "GET"
        or request.url.scheme != "https"
        or request.url.host != "api.geoapify.com"
        or request.url.port not in (None, 443)
        or request.url.userinfo
    ):
        raise RecordingError("Only GET requests to the official Geoapify HTTPS endpoint are allowed.")
    return {
        "method": request.method,
        "origin": "https://api.geoapify.com",
        "path": request.url.path,
        "params": sorted(
            [key, value] for key, value in request.url.params.multi_items()
            if key.casefold() not in SECRET_NAMES
        ),
    }


def _sanitize(value, secrets: list[str]):
    if isinstance(value, dict):
        return {
            key: _sanitize(item, secrets) for key, item in value.items()
            if key.casefold() not in SECRET_NAMES
        }
    if isinstance(value, list):
        return [_sanitize(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
    return value


def _safe_failure(error: Exception, request: httpx.Request) -> str:
    """Retain diagnostic causes while stripping credentials and request URLs."""
    secrets = [value for name, value in request.url.params.multi_items()
               if name.casefold() in SECRET_NAMES]
    variants = {variant for secret in secrets if secret
                for variant in (secret, quote(secret, safe=""), quote_plus(secret))}
    details = []
    seen = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(details) < 4:
        seen.add(id(current))
        message = str(current)
        for secret in sorted(variants, key=len, reverse=True):
            message = message.replace(secret, "[REDACTED]")
        message = re.sub(r"https?://[^\s<>\"']+", "[request URL omitted]", message)
        message = " ".join(message.split())[:600]
        detail = f"{type(current).__name__}: {message or 'No message provided'}"
        if detail not in details:
            details.append(detail)
        current = current.__cause__ or current.__context__
    return "Capture failed. " + " Caused by ".join(details) + ". No automatic retry was made."


class RecordingTransport(httpx.AsyncBaseTransport):
    """Replay by default, with explicit, bounded live capture on cache misses."""

    def __init__(
        self, directory: Path, *, capture: bool = False, refresh: bool = False,
        max_live_calls: int = 1, upstream: httpx.AsyncBaseTransport | None = None,
    ):
        if refresh and not capture:
            raise RecordingError("Refresh requires capture mode.")
        if max_live_calls < 1:
            raise RecordingError("The live-call limit must be positive.")
        self.directory = directory
        self.capture = capture
        self.refresh = refresh
        self.max_live_calls = max_live_calls
        self.live_calls = 0
        self.cache_hits = 0
        self.last_path: Path | None = None
        self._upstream = upstream
        self._lock = asyncio.Lock()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        identity = request_identity(request)
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        path = self.directory / (digest + ".json")
        self.last_path = path
        async with self._lock:
            if path.exists() and not self.refresh:
                try:
                    saved = json.loads(path.read_text())
                    if saved["format_version"] != FORMAT_VERSION or saved["request"] != identity:
                        raise ValueError()
                    status, body = saved["status"], saved["body"]
                    if not isinstance(status, int) or not 100 <= status <= 599:
                        raise ValueError()
                except (OSError, ValueError, KeyError, TypeError):
                    raise RecordingError("Recording is invalid. Inspect it before explicitly refreshing.") from None
                self.cache_hits += 1
                return httpx.Response(status, json=body, request=request)
            if not self.capture:
                raise RecordingError("No matching recording. Capture this case explicitly first.")
            if self.live_calls >= self.max_live_calls:
                raise RecordingError("Live-call budget exhausted.")
            key = request.url.params.get("apiKey", "")
            if not key or key == "offline-replay":
                raise RecordingError("Capture requires GEOAPIFY_API_KEY in the runtime configuration.")
            self.directory.mkdir(parents=True, exist_ok=True)
            # Exclude competing captures for the same query across processes.
            lock_path = path.with_suffix(".lock")
            try:
                lock_file = lock_path.open("x")
            except FileExistsError:
                raise RecordingError("This query is already being captured. Inspect its lock before retrying.") from None
            try:
                self.live_calls += 1
                if self._upstream is None:
                    self._upstream = httpx.AsyncHTTPTransport(retries=0)
                try:
                    response = await self._upstream.handle_async_request(request)
                    try:
                        await response.aread()
                        body = response.json()
                        status = response.status_code
                    finally:
                        await response.aclose()
                except (httpx.HTTPError, ValueError) as error:
                    raise RecordingError(_safe_failure(error, request)) from None
                secrets = [value for name, value in request.url.params.multi_items()
                           if name.casefold() in SECRET_NAMES]
                saved = {
                    "format_version": FORMAT_VERSION,
                    "captured_at": datetime.now(timezone.utc).isoformat(),
                    "request": _sanitize(identity, secrets),
                    "status": status,
                    "body": _sanitize(body, secrets),
                }
                temporary = path.with_suffix(".tmp")
                try:
                    temporary.write_text(json.dumps(saved, indent=2, ensure_ascii=False) + "\n")
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
                return httpx.Response(status, json=saved["body"], request=request)
            finally:
                lock_file.close()
                lock_path.unlink(missing_ok=True)

    async def aclose(self):
        if self._upstream is not None:
            await self._upstream.aclose()
