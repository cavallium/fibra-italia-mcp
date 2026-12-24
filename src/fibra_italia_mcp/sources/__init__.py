"""Shared HTTP transport helpers, byte caps, and session isolation factories for source adapters."""

from __future__ import annotations

import asyncio
import http.cookiejar
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from weakref import WeakKeyDictionary

import httpx

from fibra_italia_mcp import __version__

MAX_HTTP_BYTES: int = 10 * 1024 * 1024  # 10 MB hard cap on all remote HTTP responses
USER_AGENT: str = f"fibra-italia-mcp/{__version__} (+https://github.com/cavallium/fibra-italia-mcp)"

ARUBA_CONCURRENCY_LIMIT: int = 2
ARUBA_SEMAPHORE: asyncio.Semaphore = asyncio.Semaphore(ARUBA_CONCURRENCY_LIMIT)
_LOOP_ARUBA_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


class ResponseTooLargeError(ValueError):
    """Raised when an HTTP response exceeds the configured byte limit."""


def get_aruba_semaphore() -> asyncio.Semaphore:
    """Return a concurrency-2 asyncio.Semaphore bound to the active event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return ARUBA_SEMAPHORE
    sem = _LOOP_ARUBA_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(ARUBA_CONCURRENCY_LIMIT)
        _LOOP_ARUBA_SEMAPHORES[loop] = sem
    return sem


def create_stateless_client(
    *,
    timeout: float | httpx.Timeout = 20.0,
    user_agent: str = USER_AGENT,
) -> httpx.AsyncClient:
    """Create a pooled AsyncClient whose cookie jar rejects all cookies (zero persistence)."""
    client = httpx.AsyncClient(
        headers={"User-Agent": user_agent},
        follow_redirects=True,
        timeout=timeout,
    )
    client.cookies.jar.set_policy(
        http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
    )
    return client


@asynccontextmanager
async def create_isolated_session_client(
    *,
    timeout: float | httpx.Timeout = 15.0,
    user_agent: str = USER_AGENT,
) -> AsyncIterator[httpx.AsyncClient]:
    """Yield a fresh AsyncClient with an isolated cookie jar for a single stateful lookup."""
    client = httpx.AsyncClient(
        cookies=httpx.Cookies(),
        headers={"User-Agent": user_agent},
        follow_redirects=True,
        timeout=timeout,
    )
    try:
        yield client
    finally:
        await client.aclose()


async def fetch_bytes_limited(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int = MAX_HTTP_BYTES,
    **kwargs: Any,
) -> bytes:
    """Stream an HTTP response and enforce a strict maximum byte limit."""
    async with client.stream(method, url, **kwargs) as response:
        response.raise_for_status()

        content_length = response.headers.get("content-length")
        if content_length is not None:
            try:
                declared_size = int(content_length)
            except ValueError:
                declared_size = -1
            if declared_size > max_bytes:
                raise ResponseTooLargeError(
                    f"Response Content-Length {declared_size} exceeds limit of {max_bytes} bytes"
                )

        buf = bytearray()
        async for chunk in response.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ResponseTooLargeError(
                    f"Response body exceeded limit of {max_bytes} bytes"
                )
        return bytes(buf)


__all__ = [
    "ARUBA_CONCURRENCY_LIMIT",
    "ARUBA_SEMAPHORE",
    "MAX_HTTP_BYTES",
    "ResponseTooLargeError",
    "USER_AGENT",
    "create_isolated_session_client",
    "create_stateless_client",
    "fetch_bytes_limited",
    "get_aruba_semaphore",
]
