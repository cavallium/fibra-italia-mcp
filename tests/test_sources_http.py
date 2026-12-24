"""Unit tests for shared HTTP transport helpers in fibra_italia_mcp.sources."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from fibra_italia_mcp import __main__ as main_mod
from fibra_italia_mcp import sources as sources_mod
from fibra_italia_mcp.normalization import is_env_truthy
from fibra_italia_mcp.sources import (
    ARUBA_CONCURRENCY_LIMIT,
    ResponseTooLargeError,
    create_isolated_session_client,
    create_stateless_client,
    fetch_bytes_limited,
    get_aruba_semaphore,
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

    async def test_checks_size_before_extending_buffer_with_64k_chunks(self) -> None:
        """R2A-11: stream with chunk_size=65536 and fail before appending oversized chunk."""
        recorded_chunk_sizes: list[int | None] = []

        class _SpyResponse:
            def __init__(self) -> None:
                self.headers: dict[str, str] = {}

            def raise_for_status(self) -> None:
                return None

            async def aiter_bytes(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
                recorded_chunk_sizes.append(chunk_size)
                yield b"a" * 600
                yield b"b" * 600

        class _SpyStreamCtx:
            async def __aenter__(self) -> _SpyResponse:
                return _SpyResponse()

            async def __aexit__(self, *args: object) -> None:
                return None

        class _SpyClient:
            def stream(self, method: str, url: str, **kwargs: object) -> _SpyStreamCtx:
                del method, url, kwargs
                return _SpyStreamCtx()

        with pytest.raises(ResponseTooLargeError, match="exceeded limit"):
            await fetch_bytes_limited(
                _SpyClient(),  # type: ignore[arg-type]
                "GET",
                "https://limit.example.test/spy",
                max_bytes=1000,
            )

        assert recorded_chunk_sizes == [65536]

    async def test_rejects_negative_max_bytes(self) -> None:
        """R3A-11: fetch_bytes_limited must reject negative max_bytes immediately."""
        async with create_stateless_client() as client:
            with pytest.raises(ValueError, match="max_bytes must be >= 0"):
                await fetch_bytes_limited(
                    client,
                    "GET",
                    "https://limit.example.test/neg",
                    max_bytes=-1,
                )


class TestArubaSemaphoreAndEnvHelpers:
    def test_no_import_time_aruba_semaphore_global(self) -> None:
        assert ARUBA_CONCURRENCY_LIMIT == 2
        assert not hasattr(sources_mod, "ARUBA_SEMAPHORE")
        assert not hasattr(sources_mod, "is_env_truthy")

    async def test_get_aruba_semaphore_returns_loop_bound_instance(self) -> None:
        sem1 = get_aruba_semaphore()
        sem2 = get_aruba_semaphore()
        assert sem1 is sem2
        assert isinstance(sem1, asyncio.Semaphore)

    def test_get_aruba_semaphore_isolated_per_event_loop_and_requires_running_loop(self) -> None:
        with pytest.raises(RuntimeError, match="no running event loop"):
            get_aruba_semaphore()

        async def _grab() -> asyncio.Semaphore:
            return get_aruba_semaphore()

        sem_a = asyncio.run(_grab())
        sem_b = asyncio.run(_grab())
        assert sem_a is not sem_b

    async def test_create_isolated_session_client_closes_on_exit(self) -> None:
        async with create_isolated_session_client() as client:
            assert isinstance(client, httpx.AsyncClient)
            assert client.is_closed is False
        assert client.is_closed is True

    @pytest.mark.parametrize(
        ("val", "expected"),
        [
            ("1", True),
            ("true", True),
            ("TRUE", True),
            (" Yes ", True),
            ("0", False),
            ("false", False),
            ("no", False),
            ("", False),
            (None, False),
        ],
    )
    def test_is_env_truthy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        val: str | None,
        expected: bool,
    ) -> None:
        if val is None:
            monkeypatch.delenv("FIBRA_ITALIA_TEST_FLAG", raising=False)
        else:
            monkeypatch.setenv("FIBRA_ITALIA_TEST_FLAG", val)
        assert is_env_truthy("FIBRA_ITALIA_TEST_FLAG") is expected

    def test_configure_stderr_logging_uses_env_truthy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = logging.getLogger()
        orig_handlers = root.handlers[:]
        orig_level = root.level
        try:
            monkeypatch.setenv("FIBRA_ITALIA_DEBUG", "true")
            main_mod.configure_stderr_logging()
            assert root.level == logging.DEBUG
            assert any(
                isinstance(h, logging.StreamHandler) and h.stream is sys.stderr
                for h in root.handlers
            )

            monkeypatch.setenv("FIBRA_ITALIA_DEBUG", "0")
            main_mod.configure_stderr_logging()
            assert root.level == logging.WARNING
            assert any(
                isinstance(h, logging.StreamHandler) and h.stream is sys.stderr
                for h in root.handlers
            )
        finally:
            root.handlers[:] = orig_handlers
            root.setLevel(orig_level)
