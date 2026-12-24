"""Unit tests for DiskCache and TTLLRUCache."""

import asyncio
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from fibra_italia_mcp.cache import (
    CachedDatasetLoader,
    DiskCache,
    TTLLRUCache,
    resolve_default_cache_dir,
)
from fibra_italia_mcp.models import CivicSourceResult


async def _wait_for_waiters(
    cache: DiskCache,
    key: str,
    expected: int,
    *,
    timeout: float = 2.0,
) -> None:
    """Deterministically poll until the loop-local in-flight entry reaches expected waiters."""

    async def _poll() -> None:
        while True:
            entry = cache._get_loop_inflight().get(key)
            if entry is not None and entry.waiters == expected:
                return
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout=timeout)


class TestDiskCache:
    def test_creates_dir_with_0700_mode(self, tmp_path: Path) -> None:
        cache_dir = tmp_path / "fibra-cache"
        cache = DiskCache(cache_dir=cache_dir)
        written = cache.put("test.txt", b"hello")

        mode = stat.S_IMODE(cache_dir.stat().st_mode)
        assert mode == 0o700
        assert stat.S_IMODE(written.stat().st_mode) == 0o600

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
        with pytest.raises(ValueError, match="Invalid cache key"):
            cache.put(bad_key, b"data")
        with pytest.raises(ValueError, match="Invalid cache key"):
            cache.get(bad_key, ttl_seconds=60)
        with pytest.raises(ValueError, match="Invalid cache key"):
            cache.get_mtime_and_size(bad_key)

    def test_ensure_dir_does_not_chmod_shared_sticky_or_world_writable_dir(
        self, tmp_path: Path
    ) -> None:
        sticky_dir = tmp_path / "shared-sticky"
        sticky_dir.mkdir(mode=0o755)
        os.chmod(sticky_dir, 0o1777)
        before_mode = stat.S_IMODE(sticky_dir.stat().st_mode)

        cache = DiskCache(cache_dir=sticky_dir)
        cache.put("item.bin", b"ok")

        after_mode = stat.S_IMODE(sticky_dir.stat().st_mode)
        assert after_mode == before_mode

        world_dir = tmp_path / "shared-world"
        world_dir.mkdir(mode=0o755)
        os.chmod(world_dir, 0o777)
        before_world = stat.S_IMODE(world_dir.stat().st_mode)

        cache_world = DiskCache(cache_dir=world_dir)
        cache_world.put("item.bin", b"ok")
        assert stat.S_IMODE(world_dir.stat().st_mode) == before_world

    def test_get_mtime_and_size(self, tmp_path: Path) -> None:
        cache = DiskCache(cache_dir=tmp_path)
        assert cache.get_mtime_and_size("absent.bin") is None

        cache.put("present.bin", b"1234567")
        meta = cache.get_mtime_and_size("present.bin")
        assert meta is not None
        mtime, size = meta
        assert size == 7
        assert mtime > 0.0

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
        await _wait_for_waiters(cache, "shared.bin", 5)
        assert calls == 1
        release.set()

        results = await asyncio.gather(*tasks)
        assert calls == 1
        assert all(r == (b"coalesced-data", False, 0.0) for r in results)
        # In-flight registry must be empty after all waiters exit
        assert len(cache._get_loop_inflight()) == 0

    async def test_single_flight_coalesces_concurrent_errors_without_retrying_per_waiter(
        self, tmp_path: Path
    ) -> None:
        cache = DiskCache(cache_dir=tmp_path)
        calls = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def failing_fetcher() -> bytes:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            raise RuntimeError("upstream 503")

        tasks = [
            asyncio.create_task(cache.get_or_fetch("err.bin", 60.0, failing_fetcher))
            for _ in range(5)
        ]
        await started.wait()
        await _wait_for_waiters(cache, "err.bin", 5)
        assert calls == 1
        release.set()

        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        assert calls == 1
        assert all(isinstance(o, RuntimeError) and "upstream 503" in str(o) for o in outcomes)
        assert len(cache._get_loop_inflight()) == 0

        # Subsequent call after failure starts a fresh fetch
        async def recovery_fetcher() -> bytes:
            nonlocal calls
            calls += 1
            return b"recovered"

        data, is_stale, stale_age = await cache.get_or_fetch("err.bin", 60.0, recovery_fetcher)
        assert calls == 2
        assert (data, is_stale, stale_age) == (b"recovered", False, 0.0)

    async def test_single_flight_cancellation_of_one_waiter_does_not_abort_others(
        self, tmp_path: Path
    ) -> None:
        cache = DiskCache(cache_dir=tmp_path)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_fetcher() -> bytes:
            started.set()
            await release.wait()
            return b"survived"

        t1 = asyncio.create_task(cache.get_or_fetch("cancel.bin", 60.0, slow_fetcher))
        t2 = asyncio.create_task(cache.get_or_fetch("cancel.bin", 60.0, slow_fetcher))
        await started.wait()
        await _wait_for_waiters(cache, "cancel.bin", 2)

        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        release.set()
        assert await t2 == (b"survived", False, 0.0)
        assert len(cache._get_loop_inflight()) == 0

    async def test_single_flight_all_waiters_cancelled_cleans_up_and_recovers(
        self, tmp_path: Path
    ) -> None:
        cache = DiskCache(cache_dir=tmp_path)
        started = asyncio.Event()
        release = asyncio.Event()
        cancelled_fetch = asyncio.Event()

        async def slow_fetcher() -> bytes:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled_fetch.set()
                raise
            return b"never"

        t1 = asyncio.create_task(cache.get_or_fetch("allcancel.bin", 60.0, slow_fetcher))
        t2 = asyncio.create_task(cache.get_or_fetch("allcancel.bin", 60.0, slow_fetcher))
        await started.wait()
        await _wait_for_waiters(cache, "allcancel.bin", 2)

        t1.cancel()
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        with pytest.raises(asyncio.CancelledError):
            await t2

        await asyncio.wait_for(cancelled_fetch.wait(), timeout=2.0)
        assert len(cache._get_loop_inflight()) == 0

        async def fresh_fetcher() -> bytes:
            return b"fresh-after-cancel"

        assert await cache.get_or_fetch("allcancel.bin", 60.0, fresh_fetcher) == (
            b"fresh-after-cancel",
            False,
            0.0,
        )

    def test_inflight_isolated_per_event_loop(self, tmp_path: Path) -> None:
        """R3A-1: _inflight map is scoped per running event loop via WeakKeyDictionary."""
        cache = DiskCache(cache_dir=tmp_path)

        async def _check_loop_inflight(payload: bytes) -> tuple[bytes, bool, float]:
            async def fetcher() -> bytes:
                return payload

            return await cache.get_or_fetch("loop_key.bin", 0.0, fetcher)

        res1 = asyncio.run(_check_loop_inflight(b"loop-1"))
        res2 = asyncio.run(_check_loop_inflight(b"loop-2"))
        assert res1 == (b"loop-1", False, 0.0)
        assert res2 == (b"loop-2", False, 0.0)

        # Even if a foreign loop left a live entry in its own loop map, a new loop is unaffected
        foreign_loop = asyncio.new_event_loop()
        try:
            started = False

            async def _leave_entry() -> None:
                nonlocal started
                started = True
                inflight = cache._get_loop_inflight()
                # Create a pending task in foreign_loop without cancelling it yet
                fut: asyncio.Future[tuple[bytes, bool, float]] = foreign_loop.create_future()
                task = foreign_loop.create_task(asyncio.sleep(10))
                inflight["poison.bin"] = type("_Stub", (), {"task": task, "waiters": 1})()  # type: ignore[assignment]
                del fut

            foreign_loop.run_until_complete(_leave_entry())
            assert started

            async def _fetch_in_new_loop() -> tuple[bytes, bool, float]:
                async def fetcher() -> bytes:
                    return b"clean-new-loop"

                return await cache.get_or_fetch("poison.bin", 60.0, fetcher)

            assert asyncio.run(_fetch_in_new_loop()) == (b"clean-new-loop", False, 0.0)
        finally:
            for pending in asyncio.all_tasks(foreign_loop):
                pending.cancel()
            foreign_loop.run_until_complete(
                asyncio.gather(*asyncio.all_tasks(foreign_loop), return_exceptions=True)
            )
            foreign_loop.close()

    def test_ensure_dir_and_put_work_without_posix_geteuid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R3A-2: Windows has no os.geteuid(); DiskCache must skip POSIX uid/chmod hardening."""
        monkeypatch.setattr(os, "geteuid", None, raising=False)
        cache_dir = tmp_path / "win-cache"
        cache_dir.mkdir()
        cache = DiskCache(cache_dir=cache_dir)
        written = cache.put("win.bin", b"windows-ok")
        assert written.read_bytes() == b"windows-ok"

    async def test_unreadable_or_obstructed_cache_dir_degrades_gracefully(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R3A-9: get/get_mtime_and_size catch OSError and degrade to live fetch."""
        obstructed = tmp_path / "not-a-dir"
        obstructed.write_bytes(b"blocker")
        cache = DiskCache(cache_dir=obstructed)

        with caplog.at_level("WARNING"):
            assert cache.get("item.bin", 60.0) is None
            assert cache.get_mtime_and_size("item.bin") is None

        async def fetcher() -> bytes:
            return b"live-fallback"

        with caplog.at_level("WARNING"):
            result = await cache.get_or_fetch("item.bin", 60.0, fetcher)
        assert result == (b"live-fallback", False, 0.0)
        assert any(
            "cache miss" in rec.message or "persist" in rec.message for rec in caplog.records
        )

        # Also test permission-denied directory when not running as root
        geteuid = getattr(os, "geteuid", None)
        if geteuid is not None and geteuid() != 0:
            locked_dir = tmp_path / "locked-cache"
            locked_dir.mkdir(mode=0o700)
            locked_cache = DiskCache(cache_dir=locked_dir)
            locked_cache.put("locked.bin", b"secret")
            os.chmod(locked_dir, 0o000)
            try:
                assert locked_cache.get("locked.bin", 60.0) is None
                assert locked_cache.get_mtime_and_size("locked.bin") is None
                assert await locked_cache.get_or_fetch("locked.bin", 60.0, fetcher) == (
                    b"live-fallback",
                    False,
                    0.0,
                )
            finally:
                os.chmod(locked_dir, 0o700)

    def test_put_unlinks_temp_file_on_write_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = DiskCache(cache_dir=tmp_path)

        def fail_replace(src: object, dst: object) -> None:
            del src, dst
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError, match="disk full"):
            cache.put("fail.bin", b"abc")

        assert list(tmp_path.iterdir()) == []

    async def test_get_or_fetch_returns_fresh_bytes_when_disk_put_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache = DiskCache(cache_dir=tmp_path)

        def broken_put(key: str, data: bytes) -> Path:
            del key, data
            raise OSError("read-only filesystem")

        monkeypatch.setattr(cache, "put", broken_put)

        async def fetcher() -> bytes:
            return b"fresh-payload"

        with caplog.at_level("WARNING"):
            result = await cache.get_or_fetch("ro.bin", 60.0, fetcher)

        assert result == (b"fresh-payload", False, 0.0)
        assert any("read-only filesystem" in rec.message for rec in caplog.records)

    def test_r4a6_put_rejects_empty_payload_and_get_treats_zero_byte_as_miss(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R4A-6: DiskCache refuses empty payloads and treats 0-byte files as cache misses."""
        cache = DiskCache(cache_dir=tmp_path)
        with pytest.raises(ValueError, match="Refusing to cache empty payload"):
            cache.put("empty.bin", b"")
        assert not (tmp_path / "empty.bin").exists()

        zero_file = tmp_path / "corrupt.bin"
        zero_file.write_bytes(b"")
        with caplog.at_level("WARNING"):
            assert cache.get("corrupt.bin", 60.0) is None
        assert cache.get_mtime_and_size("corrupt.bin") is None
        assert any("empty" in rec.message.lower() for rec in caplog.records)

    async def test_r4a6_get_or_fetch_refetches_over_zero_byte_and_rejects_empty_fetch(
        self, tmp_path: Path
    ) -> None:
        """R4A-6: 0-byte file never poisons get_or_fetch; empty fetch falls back to stale/raises."""
        cache = DiskCache(cache_dir=tmp_path)
        (tmp_path / "corrupt.bin").write_bytes(b"")

        async def good_fetcher() -> bytes:
            return b"recovered-bytes"

        assert await cache.get_or_fetch("corrupt.bin", 60.0, good_fetcher) == (
            b"recovered-bytes",
            False,
            0.0,
        )

        # Backdate valid file and return empty bytes -> must serve stale fallback
        old_time = time.time() - 300.0
        os.utime(tmp_path / "corrupt.bin", (old_time, old_time))

        async def empty_fetcher() -> bytes:
            return b""

        data, is_stale, stale_age = await cache.get_or_fetch("corrupt.bin", 60.0, empty_fetcher)
        assert data == b"recovered-bytes"
        assert is_stale is True
        assert stale_age >= 290.0

        # Empty fetch without any stale cache raises ValueError
        with pytest.raises(ValueError, match="empty payload"):
            await cache.get_or_fetch("brand_new.bin", 60.0, empty_fetcher)

    def test_r4a7_rejects_symlinks_without_clobber_or_read(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R4A-7: reject sibling, external, and dangling symlinks on put/get/stat."""
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()

        cache = DiskCache(cache_dir=cache_dir)
        sibling = cache.put("victim.bin", b"precious-sibling")
        outside = outside_dir / "secret.txt"
        outside.write_bytes(b"top-secret")

        sibling_link = cache_dir / "sib_link.bin"
        sibling_link.symlink_to(sibling)
        outside_link = cache_dir / "ext_link.bin"
        outside_link.symlink_to(outside)
        dangling_link = cache_dir / "dangling.bin"
        dangling_link.symlink_to(outside_dir / "missing.txt")

        for key in ("sib_link.bin", "ext_link.bin", "dangling.bin"):
            with pytest.raises(ValueError, match="symlink"):
                cache.put(key, b"overwrite-attempt")
            with caplog.at_level("WARNING"):
                assert cache.get(key, 60.0) is None
            assert cache.get_mtime_and_size(key) is None

        assert sibling.read_bytes() == b"precious-sibling"
        assert outside.read_bytes() == b"top-secret"
        assert any("cache miss" in rec.message.lower() for rec in caplog.records)

    @pytest.mark.parametrize("blank_dir", ["", "   ", "\t\n"])
    def test_r4a8_blank_string_cache_dir_falls_back_to_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank_dir: str
    ) -> None:
        """R4A-8: DiskCache('') / DiskCache('   ') never binds Path('.') or chmods CWD."""
        custom_default = tmp_path / "default-cache"
        monkeypatch.setenv("FIBRA_ITALIA_CACHE_DIR", str(custom_default))
        cache = DiskCache(cache_dir=blank_dir)
        assert cache.cache_dir == resolve_default_cache_dir() == custom_default
        assert cache.cache_dir != Path(".")

    def test_r5a6_zero_ttl_always_stale_and_non_finite_ttl_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R5A-6: ttl_seconds==0.0 always marks stale even on coarse clocks; NaN/inf rejected."""
        cache = DiskCache(cache_dir=tmp_path)
        written = cache.put("zero_ttl.bin", b"data")
        st = written.stat()
        # Simulate coarse clock where time.time() == st_mtime (age == 0.0)
        monkeypatch.setattr(time, "time", lambda: st.st_mtime)
        res = cache.get("zero_ttl.bin", ttl_seconds=0.0)
        assert res is not None
        assert res[0] == b"data"
        assert res[1] is True

        for bad_ttl in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValueError, match="finite"):
                cache.get("zero_ttl.bin", ttl_seconds=bad_ttl)
            with pytest.raises(ValueError, match="finite"):
                cache.get_with_identity("zero_ttl.bin", ttl_seconds=bad_ttl)

    def test_r5a5_file_identity_and_get_with_identity(self, tmp_path: Path) -> None:
        """R5A-5: get_file_identity & get_with_identity return 4-tuple (mtime_ns,size,ino,dev)."""
        cache = DiskCache(cache_dir=tmp_path)
        assert cache.get_file_identity("missing.bin") is None
        cache.put("ident.bin", b"payload-1")

        ident = cache.get_file_identity("ident.bin")
        assert ident is not None
        assert len(ident) == 4
        with_ident = cache.get_with_identity("ident.bin", ttl_seconds=60.0)
        assert with_ident is not None
        data, is_stale, _age, read_ident = with_ident
        assert data == b"payload-1"
        assert is_stale is False
        assert read_ident == ident

        # Symlink rejected
        link = tmp_path / "link.bin"
        link.symlink_to(tmp_path / "ident.bin")
        assert cache.get_file_identity("link.bin") is None
        assert cache.get_with_identity("link.bin", ttl_seconds=60.0) is None

    async def test_r5a9_expired_refresh_avoids_triple_disk_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R5A-9: expired get_or_fetch does 0 full reads on fresh fetch and <=1 on stale error."""
        cache = DiskCache(cache_dir=tmp_path)
        cache.put("big.bin", b"stale-payload")
        old_time = time.time() - 300.0
        os.utime(tmp_path / "big.bin", (old_time, old_time))

        real_fdopen = os.fdopen
        read_count = 0

        def counting_fdopen(fd: int, mode: str = "r", *args: object, **kwargs: object) -> object:
            f = real_fdopen(fd, mode, *args, **kwargs)  # type: ignore[call-overload]
            orig_read = f.read

            def _tracked_read(*rargs: object, **rkwargs: object) -> object:
                nonlocal read_count
                read_count += 1
                return orig_read(*rargs, **rkwargs)

            f.read = _tracked_read  # type: ignore[method-assign]
            return f

        monkeypatch.setattr(os, "fdopen", counting_fdopen)

        async def fresh_fetcher() -> bytes:
            return b"fresh-payload"

        data, is_stale, _ = await cache.get_or_fetch("big.bin", 60.0, fresh_fetcher)
        assert data == b"fresh-payload"
        assert is_stale is False
        assert read_count == 0

        # Backdate again and fail fetch -> at most 1 full disk read for stale fallback
        os.utime(tmp_path / "big.bin", (old_time, old_time))

        async def failing_fetcher() -> bytes:
            raise RuntimeError("boom")

        data2, is_stale2, _ = await cache.get_or_fetch("big.bin", 60.0, failing_fetcher)
        assert data2 == b"fresh-payload"
        assert is_stale2 is True
        assert read_count == 1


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

    def test_set_if_cacheable_mapping_path(self) -> None:
        cache: TTLLRUCache[str, dict[str, object]] = TTLLRUCache(maxsize=10, ttl_seconds=60.0)
        assert cache.set_if_cacheable("ok_map", {"status": "ok", "v": 1}) is True
        assert cache.set_if_cacheable("nf_map", {"status": "not_found"}) is True
        assert cache.set_if_cacheable("err_map", {"status": "error"}) is False
        assert cache.set_if_cacheable("empty_map", {}) is False
        assert cache.get("ok_map") == {"status": "ok", "v": 1}
        assert cache.get("err_map") is None
        assert cache.get("empty_map") is None

    @pytest.mark.parametrize("bad_ttl", [0.0, -5.0, float("nan"), float("inf"), float("-inf")])
    def test_set_rejects_non_positive_or_non_finite_ttl(self, bad_ttl: float) -> None:
        with pytest.raises(ValueError, match="ttl_seconds must be > 0"):
            TTLLRUCache(maxsize=4, ttl_seconds=bad_ttl)

        cache: TTLLRUCache[str, int] = TTLLRUCache(maxsize=4, ttl_seconds=60.0)
        with pytest.raises(ValueError, match="ttl_seconds must be > 0"):
            cache.set("k", 1, ttl_seconds=bad_ttl)

    def test_purges_expired_entries_before_lru_eviction(self) -> None:
        now = 100.0
        cache: TTLLRUCache[str, str] = TTLLRUCache(maxsize=2, ttl_seconds=60.0, clock=lambda: now)
        cache.set("live_old", "keep", ttl_seconds=60.0)
        cache.set("short_recent", "expire", ttl_seconds=5.0)
        # Advance clock past short_recent expiry while live_old is still valid
        now = 110.0
        cache.set("new_entry", "fresh", ttl_seconds=60.0)

        assert cache.get("short_recent") is None
        assert cache.get("live_old") == "keep"
        assert cache.get("new_entry") == "fresh"
        assert len(cache) == 2

    def test_defensive_deep_copy_protects_pydantic_models_and_mutable_objects(self) -> None:
        model_cache: TTLLRUCache[str, CivicSourceResult] = TTLLRUCache(maxsize=4, ttl_seconds=60.0)
        original = CivicSourceResult(
            source="aruba_live",
            source_kind="live_commercial",
            status="ok",
            ftth_status="available",
            best_technology="FTTH",
            wholesalers=["Open Fiber"],
            caveats=["initial"],
            details={"nested": ["a"]},
        )
        model_cache.set("k", original)
        # Mutate original after set()
        original.wholesalers.append("Tampered")
        original.caveats.append("mutated")
        original.details["nested"].append("b")

        got1 = model_cache.get("k")
        assert got1 is not None
        assert got1.wholesalers == ["Open Fiber"]
        assert got1.caveats == ["initial"]
        assert got1.details == {"nested": ["a"]}

        # Mutate returned model after get()
        got1.wholesalers.append("Corrupted")
        got1.caveats.append("bad")
        got1.details["nested"].append("c")

        got2 = model_cache.get("k")
        assert got2 is not None
        assert got2.wholesalers == ["Open Fiber"]
        assert got2.caveats == ["initial"]
        assert got2.details == {"nested": ["a"]}

        dict_cache: TTLLRUCache[str, dict[str, list[int]]] = TTLLRUCache(
            maxsize=4, ttl_seconds=60.0
        )
        payload = {"nums": [1, 2]}
        dict_cache.set("d", payload)
        payload["nums"].append(3)
        got_d = dict_cache.get("d")
        assert got_d == {"nums": [1, 2]}
        assert got_d is not None
        got_d["nums"].append(99)
        assert dict_cache.get("d") == {"nums": [1, 2]}

    def test_contains_handles_present_expired_and_foreign_key_types(self) -> None:
        now = 50.0
        cache: TTLLRUCache[str, int] = TTLLRUCache(maxsize=4, ttl_seconds=10.0, clock=lambda: now)
        cache.set("k", 1)
        assert "k" in cache
        assert "missing" not in cache
        assert 123 not in cache
        now = 65.0
        assert "k" not in cache

    def test_r5d8_clear_empties_cache(self) -> None:
        """R5D-8: direct unit coverage for TTLLRUCache.clear()."""
        cache: TTLLRUCache[str, int] = TTLLRUCache(maxsize=4, ttl_seconds=60.0)
        cache.set("a", 1)
        cache.set("b", 2)
        assert len(cache) == 2
        cache.clear()
        assert len(cache) == 0
        assert cache.get("a") is None
        assert "b" not in cache


class TestCachedDatasetLoader:
    async def test_warm_hit_skips_disk_read_and_parse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R4B-8: warm path validates mtime/size only without reading disk or re-parsing."""
        cache = DiskCache(cache_dir=tmp_path)
        parse_calls = 0
        fetch_calls = 0

        def parser(raw: bytes) -> dict[str, str]:
            nonlocal parse_calls
            parse_calls += 1
            return {"text": raw.decode("utf-8")}

        async def fetcher() -> bytes:
            nonlocal fetch_calls
            fetch_calls += 1
            return b"hello-dataset"

        loader: CachedDatasetLoader[dict[str, str]] = CachedDatasetLoader(
            cache, "dataset.bin", 60.0, parser
        )
        val1, stale1, age1 = await loader.load(fetcher)
        assert val1 == {"text": "hello-dataset"}
        assert stale1 is False
        assert age1 == 0.0
        assert fetch_calls == 1
        assert parse_calls == 1

        # Fail if DiskCache.get is called on warm path
        def fail_get(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("Warm path must not call DiskCache.get")

        monkeypatch.setattr(cache, "get", fail_get)
        val2, stale2, age2 = await loader.load(fetcher)
        assert val2 is val1
        assert stale2 is False
        assert age2 == 0.0
        assert fetch_calls == 1
        assert parse_calls == 1

    async def test_coalesced_concurrent_cold_fetch_parses_only_once(self, tmp_path: Path) -> None:
        """R4B-8: concurrent coalesced waiters reuse the single validated parse."""
        cache = DiskCache(cache_dir=tmp_path)
        fetch_calls = 0
        parse_calls = 0
        started = asyncio.Event()
        release = asyncio.Event()

        def parser(raw: bytes) -> list[str]:
            nonlocal parse_calls
            parse_calls += 1
            return raw.decode("utf-8").splitlines()

        async def slow_fetcher() -> bytes:
            nonlocal fetch_calls
            fetch_calls += 1
            started.set()
            await release.wait()
            return b"row1\nrow2\n"

        loader: CachedDatasetLoader[list[str]] = CachedDatasetLoader(
            cache, "coalesced.csv", 60.0, parser
        )
        tasks = [asyncio.create_task(loader.load(slow_fetcher)) for _ in range(6)]
        await started.wait()
        await _wait_for_waiters(cache, "coalesced.csv", 6)
        release.set()

        results = await asyncio.gather(*tasks)
        assert fetch_calls == 1
        assert parse_calls == 1
        first_obj = results[0][0]
        assert first_obj == ["row1", "row2"]
        assert all(r[0] is first_obj and r[1] is False and r[2] == 0.0 for r in results)

    async def test_coalesced_concurrent_cold_disk_hit_parses_only_once(
        self, tmp_path: Path
    ) -> None:
        """R4B-8: concurrent waiters on a warm disk file coalesce into a single thread parse."""
        cache = DiskCache(cache_dir=tmp_path)
        cache.put("prepopulated.csv", b"a\nb\nc\n")
        parse_calls = 0
        fetch_calls = 0

        def slow_parser(raw: bytes) -> list[str]:
            nonlocal parse_calls
            time.sleep(0.03)
            parse_calls += 1
            return raw.decode("utf-8").splitlines()

        async def unused_fetcher() -> bytes:
            nonlocal fetch_calls
            fetch_calls += 1
            return b"should-not-run"

        loader: CachedDatasetLoader[list[str]] = CachedDatasetLoader(
            cache, "prepopulated.csv", 60.0, slow_parser
        )
        results = await asyncio.gather(*(loader.load(unused_fetcher) for _ in range(6)))
        assert fetch_calls == 0
        assert parse_calls == 1
        assert all(r[0] == ["a", "b", "c"] and r[1] is False and r[2] == 0.0 for r in results)

    async def test_stale_refresh_caches_by_digest_and_retries_upstream(
        self, tmp_path: Path
    ) -> None:
        """R4B-8: stale fallback caches parsed T by digest and keeps expires_at=0 for retries."""
        cache = DiskCache(cache_dir=tmp_path)
        cache.put("stale.csv", b"old-data")
        old_time = time.time() - 300.0
        os.utime(tmp_path / "stale.csv", (old_time, old_time))

        parse_calls = 0
        fetch_calls = 0
        should_fail = True

        def parser(raw: bytes) -> str:
            nonlocal parse_calls
            parse_calls += 1
            return raw.decode("utf-8").upper()

        async def flaky_fetcher() -> bytes:
            nonlocal fetch_calls
            fetch_calls += 1
            if should_fail:
                raise RuntimeError("upstream outage")
            return b"fresh-data"

        loader: CachedDatasetLoader[str] = CachedDatasetLoader(cache, "stale.csv", 60.0, parser)

        val1, is_stale1, age1 = await loader.load(flaky_fetcher)
        assert val1 == "OLD-DATA"
        assert is_stale1 is True
        assert age1 >= 290.0
        assert fetch_calls == 1
        assert parse_calls == 1

        # Second call during outage retries upstream but reuses digest-cached parse
        val2, is_stale2, age2 = await loader.load(flaky_fetcher)
        assert val2 == "OLD-DATA"
        assert is_stale2 is True
        assert age2 >= 290.0
        assert fetch_calls == 2
        assert parse_calls == 1

        # Recovery fetches fresh bytes and parses once
        should_fail = False
        val3, is_stale3, age3 = await loader.load(flaky_fetcher)
        assert val3 == "FRESH-DATA"
        assert is_stale3 is False
        assert age3 == 0.0
        assert fetch_calls == 3
        assert parse_calls == 2

    async def test_parser_rejection_preserves_stale_cache_and_external_overwrite_reloads(
        self, tmp_path: Path
    ) -> None:
        """R4B-8 / R5A-7: parser blocks corrupt upstream writes; external edits invalidate warm."""
        cache = DiskCache(cache_dir=tmp_path)
        cache.put("validated.bin", b"GOOD:v1")
        old_time = time.time() - 300.0
        os.utime(tmp_path / "validated.bin", (old_time, old_time))

        def parser(raw: bytes) -> str:
            text = raw.decode("utf-8")
            if not text.startswith("GOOD:"):
                raise ValueError("corrupt payload")
            return text

        async def bad_fetcher() -> bytes:
            return b"BAD:html-error-page"

        loader: CachedDatasetLoader[str] = CachedDatasetLoader(cache, "validated.bin", 60.0, parser)
        val, is_stale, _ = await loader.load(bad_fetcher)
        assert val == "GOOD:v1"
        assert is_stale is True
        assert (tmp_path / "validated.bin").read_bytes() == b"GOOD:v1"

        async def good_fetcher() -> bytes:
            return b"GOOD:v2"

        val2, is_stale2, _ = await loader.load(good_fetcher)
        assert val2 == "GOOD:v2"
        assert is_stale2 is False

        # Externally overwrite disk file with SAME length and SAME integer mtime -> inode changes!
        target = tmp_path / "validated.bin"
        orig_mtime = target.stat().st_mtime
        cache.put("validated.bin", b"GOOD:v3")
        os.utime(target, (orig_mtime, orig_mtime))
        val3, is_stale3, _ = await loader.load(good_fetcher)
        assert val3 == "GOOD:v3"
        assert is_stale3 is False

    async def test_r5a5_corrupt_within_ttl_disk_file_invalidates_and_refetches_once(
        self, tmp_path: Path
    ) -> None:
        """R5A-5: corrupt fresh disk file is unlinked and re-fetched ONCE instead of poisoning."""
        cache = DiskCache(cache_dir=tmp_path)
        cache.put("poisoned.bin", b"CORRUPT-BYTES")

        def strict_parser(raw: bytes) -> str:
            text = raw.decode("utf-8")
            if not text.startswith("OK:"):
                raise ValueError("invalid dataset")
            return text

        fetch_calls = 0

        async def good_fetcher() -> bytes:
            nonlocal fetch_calls
            fetch_calls += 1
            return b"OK:recovered"

        loader: CachedDatasetLoader[str] = CachedDatasetLoader(
            cache, "poisoned.bin", 60.0, strict_parser
        )
        val, is_stale, age = await loader.load(good_fetcher)
        assert val == "OK:recovered"
        assert is_stale is False
        assert age == 0.0
        assert fetch_calls == 1
        assert (tmp_path / "poisoned.bin").read_bytes() == b"OK:recovered"

        # If re-fetch also fails validation, do NOT loop (retries strictly ONCE)
        cache.put("poisoned2.bin", b"CORRUPT-1")
        bad_fetch_calls = 0

        async def still_bad_fetcher() -> bytes:
            nonlocal bad_fetch_calls
            bad_fetch_calls += 1
            return b"CORRUPT-2"

        loader2: CachedDatasetLoader[str] = CachedDatasetLoader(
            cache, "poisoned2.bin", 60.0, strict_parser
        )
        with pytest.raises(ValueError, match="invalid dataset"):
            await loader2.load(still_bad_fetcher)
        assert bad_fetch_calls == 1

    def test_r5a7_loader_has_no_validator_parameter(self, tmp_path: Path) -> None:
        """R5A-7: CachedDatasetLoader removed the redundant split-brain validator parameter."""
        cache = DiskCache(cache_dir=tmp_path)
        with pytest.raises(TypeError):
            CachedDatasetLoader(  # type: ignore[call-arg]
                cache,
                "k.bin",
                60.0,
                lambda raw: raw,
                validator=lambda raw: raw,
            )

    async def test_r5a5_out_of_order_concurrent_load_does_not_clobber_newer_state(
        self, tmp_path: Path
    ) -> None:
        """R5A-5: slower older parse completion never overwrites a newer loaded state."""
        cache = DiskCache(cache_dir=tmp_path)
        cache.put("race.bin", b"OLD")

        old_parse_started = asyncio.Event()
        release_old_parse = asyncio.Event()
        loop = asyncio.get_running_loop()

        def parser(raw: bytes) -> str:
            text = raw.decode("utf-8")
            if text == "OLD":
                loop.call_soon_threadsafe(old_parse_started.set)
                # Wait briefly until NEW finishes committing
                deadline = time.monotonic() + 2.0
                while not release_old_parse.is_set() and time.monotonic() < deadline:
                    time.sleep(0.005)
            return text

        async def unused_fetcher() -> bytes:
            return b"UNUSED"

        loader: CachedDatasetLoader[str] = CachedDatasetLoader(cache, "race.bin", 60.0, parser)
        t_old = asyncio.create_task(loader.load(unused_fetcher))
        await asyncio.wait_for(old_parse_started.wait(), timeout=2.0)

        # Overwrite on disk with NEW while OLD is still parsing
        cache.put("race.bin", b"NEW")
        val_new, stale_new, _ = await loader.load(unused_fetcher)
        assert val_new == "NEW"
        assert stale_new is False

        release_old_parse.set()
        val_old, _, _ = await t_old
        assert val_old == "OLD"

        # Subsequent warm load must still serve NEW (OLD did not clobber _state!)
        val_after, stale_after, _ = await loader.load(unused_fetcher)
        assert val_after == "NEW"
        assert stale_after is False

    def test_event_loop_isolation(self, tmp_path: Path) -> None:
        """R4B-8: CachedDatasetLoader safely spans multiple asyncio.run() event loops."""
        cache = DiskCache(cache_dir=tmp_path)
        loader: CachedDatasetLoader[str] = CachedDatasetLoader(
            cache, "multi_loop.bin", 0.0, lambda raw: raw.decode("utf-8")
        )

        async def _load_payload(payload: bytes) -> str:
            async def fetcher() -> bytes:
                return payload

            value, _, _ = await loader.load(fetcher)
            return value

        assert asyncio.run(_load_payload(b"loop-a")) == "loop-a"
        assert asyncio.run(_load_payload(b"loop-b")) == "loop-b"
