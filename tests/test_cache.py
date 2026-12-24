"""Unit tests for DiskCache and TTLLRUCache."""

import asyncio
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from fibra_italia_mcp.cache import DiskCache, TTLLRUCache


class TestDiskCache:
    def test_creates_dir_with_0700_mode(self, tmp_path: Path) -> None:
        cache_dir = tmp_path / "fibra-cache"
        cache = DiskCache(cache_dir=cache_dir)
        cache.put("test.txt", b"hello")

        mode = stat.S_IMODE(cache_dir.stat().st_mode)
        assert mode == 0o700

    def test_default_dir_respects_env_vars(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        custom = tmp_path / "custom-dir"
        monkeypatch.setenv("FIBRA_ITALIA_CACHE_DIR", str(custom))
        cache = DiskCache()
        assert cache.cache_dir == custom

        monkeypatch.delenv("FIBRA_ITALIA_CACHE_DIR")
        xdg = tmp_path / "xdg"
        monkeypatch.setenv("XDG_CACHE_HOME", str(xdg))
        cache_xdg = DiskCache()
        assert cache_xdg.cache_dir == xdg / "fibra-italia-mcp"

    @pytest.mark.parametrize(
        "bad_key",
        [
            "../escape.txt",
            "sub/dir.txt",
            "..",
            ".",
            "",
            "bad key.txt",
            "bad$key",
            "/etc/passwd",
            "..\\win",
        ],
    )
    def test_rejects_path_traversal_and_invalid_keys(self, tmp_path: Path, bad_key: str) -> None:
        cache = DiskCache(cache_dir=tmp_path)
        with pytest.raises(ValueError):
            cache.put(bad_key, b"data")
        with pytest.raises(ValueError):
            cache.get(bad_key, ttl_seconds=60)

    def test_atomic_put_leaves_no_temp_files_and_overwrites(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path)
        cache.put("dataset.csv", b"v1")
        cache.put("dataset.csv", b"v2-longer")

        entries = list(tmp_path.iterdir())
        assert [p.name for p in entries] == ["dataset.csv"]
        assert entries[0].read_bytes() == b"v2-longer"

    async def test_get_or_fetch_hit_and_expiry(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path)
        calls = 0

        async def fetcher() -> bytes:
            nonlocal calls
            calls += 1
            return f"payload-{calls}".encode()

        data, is_stale, stale_age = await cache.get_or_fetch("item.bin", 60.0, fetcher)
        assert data == b"payload-1"
        assert is_stale is False
        assert stale_age == 0.0
        assert calls == 1

        # Fresh hit does not call fetcher
        data2, is_stale2, stale_age2 = await cache.get_or_fetch("item.bin", 60.0, fetcher)
        assert data2 == b"payload-1"
        assert is_stale2 is False
        assert stale_age2 == 0.0
        assert calls == 1

        # Backdate mtime to force expiry
        path = tmp_path / "item.bin"
        old_time = time.time() - 120.0
        os.utime(path, (old_time, old_time))

        data3, is_stale3, stale_age3 = await cache.get_or_fetch("item.bin", 60.0, fetcher)
        assert data3 == b"payload-2"
        assert is_stale3 is False
        assert stale_age3 == 0.0
        assert calls == 2

    async def test_stale_if_error_fallback(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path)
        cache.put("agcom.csv", b"cached-agcom")
        path = tmp_path / "agcom.csv"
        old_time = time.time() - 300.0
        os.utime(path, (old_time, old_time))

        async def failing_fetcher() -> bytes:
            raise RuntimeError("AGCOM maintenance window")

        data, is_stale, stale_age = await cache.get_or_fetch("agcom.csv", 60.0, failing_fetcher)
        assert data == b"cached-agcom"
        assert is_stale is True
        assert stale_age >= 290.0

    async def test_error_without_stale_data_reraises(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path)

        async def failing_fetcher() -> bytes:
            raise RuntimeError("upstream down")

        with pytest.raises(RuntimeError, match="upstream down"):
            await cache.get_or_fetch("missing.csv", 60.0, failing_fetcher)

    async def test_refcounted_single_flight_coalescing(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path)
        calls = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_fetcher() -> bytes:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return b"coalesced-data"

        tasks = [
            asyncio.create_task(cache.get_or_fetch("shared.bin", 60.0, slow_fetcher))
            for _ in range(5)
        ]
        await started.wait()
        # Give other tasks a chance to queue on the lock
        await asyncio.sleep(0.02)
        assert calls == 1
        release.set()

        results = await asyncio.gather(*tasks)
        assert calls == 1
        assert all(r == (b"coalesced-data", False, 0.0) for r in results)
        # Lock registry must be empty after all waiters exit (refcounted cleanup)
        assert len(cache._inflight) == 0


@dataclass
class _DummyResult:
    status: str
    value: int


class TestTTLLRUCache:
    def test_lru_eviction_at_maxsize(self) -> None:
        now = 100.0
        cache: TTLLRUCache[str, int] = TTLLRUCache(maxsize=3, ttl_seconds=60.0, clock=lambda: now)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.set("c", 3)
        # Touch "a" so "b" becomes least recently used
        assert cache.get("a") == 1
        cache.set("d", 4)

        assert cache.get("b") is None
        assert cache.get("a") == 1
        assert cache.get("c") == 3
        assert cache.get("d") == 4
        assert len(cache) == 3

    def test_default_maxsize_256_and_ttl_900(self) -> None:
        cache: TTLLRUCache[str, int] = TTLLRUCache()
        assert cache.maxsize == 256
        assert cache.ttl_seconds == 900.0
        for i in range(300):
            cache.set(f"k{i}", i)
        assert len(cache) == 256
        assert cache.get("k0") is None
        assert cache.get("k299") == 299

    def test_ttl_expiry(self) -> None:
        now = 1000.0
        cache: TTLLRUCache[str, str] = TTLLRUCache(maxsize=10, ttl_seconds=15.0, clock=lambda: now)
        cache.set("k", "v")
        assert cache.get("k") == "v"
        now += 14.9
        assert cache.get("k") == "v"
        now += 0.2
        assert cache.get("k") is None
        assert len(cache) == 0

    def test_set_if_cacheable_skips_errors_and_skipped(self) -> None:
        cache: TTLLRUCache[str, _DummyResult] = TTLLRUCache(maxsize=10, ttl_seconds=60.0)

        assert cache.set_if_cacheable("ok_key", _DummyResult("ok", 1)) is True
        assert cache.set_if_cacheable("nf_key", _DummyResult("not_found", 2)) is True
        assert cache.set_if_cacheable("err_key", _DummyResult("error", 3)) is False
        assert cache.set_if_cacheable("skip_key", _DummyResult("skipped", 4)) is False

        assert cache.get("ok_key") == _DummyResult("ok", 1)
        assert cache.get("nf_key") == _DummyResult("not_found", 2)
        assert cache.get("err_key") is None
        assert cache.get("skip_key") is None
