"""Unit tests for shared HTTP transport helpers in fibra_italia_mcp.sources."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from fibra_italia_mcp.sources import (
    ResponseTooLargeError,
    create_stateless_client,
    fetch_bytes_limited,
)


class _ChunkedStream(httpx.AsyncByteStream):
    """AsyncByteStream yielding fixed chunks without a Content-Length header."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class TestStatelessClient:
    async def test_discards_set_cookie_and_never_sends_cookies_on_subsequent_requests(
        self,
    ) -> None:
        """CR-6: create_stateless_client must discard Set-Cookie and never send Cookie headers."""
        observed_cookie_headers: list[str | None] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            observed_cookie_headers.append(request.headers.get("cookie"))
            if request.url.path == "/first":
                return httpx.Response(
                    200,
                    text="ok",
                    headers={
                        "Set-Cookie": "session_id=secret123; Path=/; HttpOnly",
                    },
                )
            return httpx.Response(200, text="second")

        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://stateless.example.test/first").mock(side_effect=_handler)
            mock.get("https://stateless.example.test/second").mock(side_effect=_handler)

            async with create_stateless_client() as client:
                r1 = await client.get("https://stateless.example.test/first")
                assert r1.status_code == 200
                assert len(client.cookies) == 0

                r2 = await client.get("https://stateless.example.test/second")
                assert r2.status_code == 200
                assert len(client.cookies) == 0

        assert observed_cookie_headers == [None, None]


class TestFetchBytesLimited:
    async def test_rejects_content_length_exceeding_max_bytes(self) -> None:
        """CR-6: declared Content-Length > max_bytes raises ResponseTooLargeError immediately."""
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://limit.example.test/declared").mock(
                return_value=httpx.Response(
                    200,
                    content=b"small",
                    headers={"Content-Length": "2048"},
                )
            )
            async with create_stateless_client() as client:
                with pytest.raises(ResponseTooLargeError, match="Content-Length"):
                    await fetch_bytes_limited(
                        client,
                        "GET",
                        "https://limit.example.test/declared",
                        max_bytes=1024,
                    )

    async def test_rejects_unbounded_chunked_stream_exceeding_max_bytes(self) -> None:
        """CR-6: streamed response without Content-Length exceeding max_bytes raises error."""
        stream = _ChunkedStream([b"a" * 400, b"b" * 400, b"c" * 400])
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://limit.example.test/chunked").mock(
                return_value=httpx.Response(200, stream=stream)
            )
            async with create_stateless_client() as client:
                with pytest.raises(ResponseTooLargeError, match="exceeded limit"):
                    await fetch_bytes_limited(
                        client,
                        "GET",
                        "https://limit.example.test/chunked",
                        max_bytes=1000,
                    )

    async def test_succeeds_when_body_within_or_equal_to_max_bytes(self) -> None:
        """CR-6: responses with body size <= max_bytes succeed for both buffered and streamed."""
        exact_payload = b"x" * 1024
        chunked_payload = [b"y" * 512, b"z" * 512]

        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://limit.example.test/exact").mock(
                return_value=httpx.Response(
                    200,
                    content=exact_payload,
                    headers={"Content-Length": str(len(exact_payload))},
                )
            )
            mock.get("https://limit.example.test/chunked-ok").mock(
                return_value=httpx.Response(200, stream=_ChunkedStream(chunked_payload))
            )
            async with create_stateless_client() as client:
                got_exact = await fetch_bytes_limited(
                    client,
                    "GET",
                    "https://limit.example.test/exact",
                    max_bytes=1024,
                )
                got_chunked = await fetch_bytes_limited(
                    client,
                    "GET",
                    "https://limit.example.test/chunked-ok",
                    max_bytes=1024,
                )

        assert got_exact == exact_payload
        assert got_chunked == b"".join(chunked_payload)
