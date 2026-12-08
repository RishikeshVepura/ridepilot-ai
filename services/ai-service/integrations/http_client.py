"""Shared HTTP transport and backend service clients."""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from core.obs import truncate

logger = logging.getLogger("ai-service.tools")

QUOTE_SERVICE_URL_ENV = "QUOTE_SERVICE_URL"
BOOKING_SERVICE_URL_ENV = "BOOKING_SERVICE_URL"
DEFAULT_QUOTE_SERVICE_URL = "http://quote-service:8002"
DEFAULT_BOOKING_SERVICE_URL = "http://booking-service:8003"
UPSTREAM_TIMEOUT_SECONDS = 30.0


def _failure_kind(tool: str, method: str, status_code: int | None) -> str:
    """Only reads and idempotent confirmation may be retried after a lost reply."""
    if status_code is not None and status_code not in {408, 429} and status_code < 500:
        return "backend_rejected"
    if method.upper() == "GET" or tool == "confirm_booking":
        return "transient"
    return "uncertain_outcome"


def _quote_base_url() -> str:
    """Resolve the Quote Service base URL from the environment.

    Returns:
        The configured QUOTE_SERVICE_URL, or the docker-network default. Any
        trailing slash is stripped so path joins stay clean.
    """
    return os.getenv(QUOTE_SERVICE_URL_ENV, DEFAULT_QUOTE_SERVICE_URL).rstrip("/")


def _booking_base_url() -> str:
    """Resolve the Booking Service base URL from the environment.

    Returns:
        The configured BOOKING_SERVICE_URL, or the docker-network default. Any
        trailing slash is stripped so path joins stay clean.
    """
    return os.getenv(BOOKING_SERVICE_URL_ENV, DEFAULT_BOOKING_SERVICE_URL).rstrip("/")


class ToolError(Exception):
    """Raised internally when an upstream service call fails.

    Carries the tool, a safe message, HTTP status, and retry classification.
    Handlers convert it to a structured result for the agent loop.
    """

    def __init__(
        self,
        tool: str,
        message: str,
        *,
        status_code: int | None = None,
        failure_kind: str = "backend_rejected",
    ) -> None:
        super().__init__(message)
        self.tool = tool
        self.message = message
        self.status_code = status_code
        self.failure_kind = failure_kind


async def _request(
    tool: str,
    method: str,
    base_url: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Make one HTTP call to an upstream service and return its JSON body.

    Centralizes client construction, timeout handling, and error normalization so
    every tool behaves identically: any transport error or non-2xx response is
    converted into a :class:`ToolError` with a clean message (including the
    upstream ``detail`` when present), never a raw exception leaking upstream
    internals into the assistant's reply.

    Args:
        tool: The calling tool's name, for error attribution.
        method: HTTP method ("GET" or "POST").
        base_url: The upstream service base URL.
        path: The request path (joined to ``base_url``).
        json_body: Optional JSON request body for POSTs.

    Returns:
        The decoded JSON response body as a dict.

    Raises:
        ToolError: On connection failure, timeout, or a non-2xx status.
    """
    url = f"{base_url}{path}"
    if json_body is not None:
        logger.info("→ %s  %s %s  body=%s", tool, method, url, truncate(json_body))
    else:
        logger.info("→ %s  %s %s", tool, method, url)

    try:
        async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_SECONDS) as client:
            response = await client.request(method, url, json=json_body)
    except httpx.RequestError as exc:
        # DNS/connection/timeout — the service is unreachable or too slow.
        logger.warning("✗ %s  %s  unreachable: %s", tool, url, exc)
        raise ToolError(
            tool, f"could not reach the {tool} backend service: {exc}",
            failure_kind=_failure_kind(tool, method, None),
        ) from exc

    if response.status_code >= 400:
        # Try to surface the upstream's structured detail; fall back to text.
        detail: Any
        try:
            body = response.json()
            detail = body.get("detail", body) if isinstance(body, dict) else body
        except ValueError:
            detail = response.text
        logger.warning(
            "✗ %s  HTTP %s  detail=%s",
            tool,
            response.status_code,
            truncate(detail),
        )
        raise ToolError(
            tool,
            f"the backend rejected the request (HTTP {response.status_code}): {detail}",
            status_code=response.status_code,
            failure_kind=_failure_kind(tool, method, response.status_code),
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise ToolError(
            tool, "the backend returned a response that could not be parsed",
            failure_kind=_failure_kind(tool, method, None),
        ) from exc

    logger.info("← %s  HTTP %s  body=%s", tool, response.status_code, truncate(data))
    return data


class QuoteClient:
    async def request(
        self,
        tool: str,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await _request(
            tool, method, _quote_base_url(), path, json_body=json_body
        )


class BookingClient:
    async def request(
        self,
        tool: str,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await _request(
            tool, method, _booking_base_url(), path, json_body=json_body
        )


quote_client = QuoteClient()
booking_client = BookingClient()
