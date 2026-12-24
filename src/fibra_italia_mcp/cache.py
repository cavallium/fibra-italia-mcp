"""Atomic disk cache (with stale-if-error & single-flight coalescing) and bounded TTL LRU cache."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import os
import re
import tempfile
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, TypeVar, cast
from weakref import WeakKeyDictionary

from pydantic import BaseModel

logger = logging.getLogger(__name__)

_VALID_KEY_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")

K = TypeVar("K")
V = TypeVar("V")


def resolve_default_cache_dir() -> Path:
    """Resolve the default cache directory honoring env overrides."""
    explicit = os.environ.get("FIBRA_ITALIA_CACHE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()

    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "fibra-italia-mcp"

    return Path.home() / ".cache" / "fibra-italia-mcp"


def _consume_task_exception(task: asyncio.Task[tuple[bytes, bool, float]]) -> None:
    """Prevent 'Task exception was never retrieved' warnings when all waiters cancel."""
    if not task.cancelled():
        with contextlib.suppress(Exception):
            task.exception()


def _clone_value(value: V) -> V:
    """Return an isolated copy so caller mutations cannot corrupt cached entries."""
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    if isinstance(value, BaseModel):
        return cast(V, value.model_copy(deep=True))
    return copy.deepcopy(value)


@dataclass
class _InflightEntry:
    task: asyncio.Task[tuple[bytes, bool, float]]
    waiters: int = 0


class DiskCache:
    """Atomic flat-file disk cache with true single-flight task coalescing and stale-if-error."""

    def __init__(self, cache_dir: Path | str | None = None) -> None:
        self.cache_dir: Path = (
            Path(cache_dir).expanduser() if cache_dir is not None else resolve_default_cache_dir()
        )
        self._inflight: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, _InflightEntry]] = (
            WeakKeyDictionary()
        )

    def _get_loop_inflight(self) -> dict[str, _InflightEntry]:
        """Return the single-flight map scoped to the currently running event loop."""
        loop = asyncio.get_running_loop()
        loop_map = self._inflight.get(loop)
        if loop_map is None:
            loop_map = {}
            self._inflight[loop] = loop_map
        return loop_map

    def _ensure_dir(self) -> Path:
        created = not self.cache_dir.exists()
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        geteuid = getattr(os, "geteuid", None)
        if geteuid is None:
            return self.cache_dir

        if created:
            os.chmod(self.cache_dir, 0o700)
            return self.cache_dir

        st = self.cache_dir.stat()
        is_sticky = bool(st.st_mode & 0o1000)
        is_world_writable = bool(st.st_mode & 0o002)
        if st.st_uid == geteuid() and not is_sticky and not is_world_writable:
            os.chmod(self.cache_dir, 0o700)
        return self.cache_dir

    @staticmethod
    def _validate_key_name(key: str) -> None:
        if not key or key in {".", ".."} or ".." in key or not _VALID_KEY_RE.fullmatch(key):
            raise ValueError(f"Invalid cache key: {key!r}")

    def _resolve_key_path(self, key: str) -> Path:
        self._validate_key_name(key)

        base = self.cache_dir.resolve()
        candidate = (base / key).resolve()
        if candidate.parent != base:
            raise ValueError(f"Cache key escapes cache directory: {key!r}")
        return candidate

    def get(self, key: str, ttl_seconds: float) -> tuple[bytes, bool, float] | None:
        """Read cached bytes atomically from a single open descriptor."""
        self._validate_key_name(key)
        try:
            path = self._resolve_key_path(key)
            with path.open("rb") as f:
                stat_result = os.fstat(f.fileno())
                data = f.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning(
                "Failed to read cache key %s from disk (%s); treating as cache miss",
                key,
                exc,
            )
            return None

        age = max(0.0, time.time() - stat_result.st_mtime)
        is_stale = age > ttl_seconds
        return data, is_stale, age

    def get_mtime_and_size(self, key: str) -> tuple[float, int] | None:
        """Return (st_mtime, st_size) for a cached key without reading its contents."""
        self._validate_key_name(key)
        try:
            path = self._resolve_key_path(key)
            stat_result = path.stat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning(
                "Failed to stat cache key %s on disk (%s); treating as cache miss",
                key,
                exc,
            )
            return None
        return stat_result.st_mtime, stat_result.st_size

    def put(self, key: str, data: bytes) -> Path:
        """Atomically write bytes to cache using a unique temp file and os.replace."""
        self._ensure_dir()
        target = self._resolve_key_path(key)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.cache_dir,
                prefix=f".{key}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(data)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            if getattr(os, "geteuid", None) is not None:
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
        return target

    async def get_or_fetch(
        self,
        key: str,
        ttl_seconds: float,
        fetcher: Callable[[], Awaitable[bytes]],
    ) -> tuple[bytes, bool, float]:
        """Return fresh cached bytes or coalesce a single fetch task with stale-if-error fallback.

        Returns:
            (data, is_stale, stale_age_seconds) where stale_age_seconds is 0.0 when fresh.
        """
        # Validate key immediately before any I/O or task allocation
        self._validate_key_name(key)

        cached = await asyncio.to_thread(self.get, key, ttl_seconds)
        if cached is not None and not cached[1]:
            return cached[0], False, 0.0

        inflight = self._get_loop_inflight()
        entry = inflight.get(key)
        if entry is None or entry.task.done():
            holder: list[_InflightEntry] = []

            async def _run_fetch() -> tuple[bytes, bool, float]:
                try:
                    fresh_check = await asyncio.to_thread(self.get, key, ttl_seconds)
                    if fresh_check is not None and not fresh_check[1]:
                        return fresh_check[0], False, 0.0

                    try:
                        fresh = await fetcher()
                    except Exception as exc:
                        stale = await asyncio.to_thread(self.get, key, ttl_seconds)
                        if stale is not None:
                            logger.warning(
                                "Fetch failed for cache key %s (%s); serving stale data "
                                "(age=%.1fs)",
                                key,
                                type(exc).__name__,
                                stale[2],
                            )
                            return stale[0], True, stale[2]
                        raise

                    try:
                        await asyncio.to_thread(self.put, key, fresh)
                    except OSError as exc:
                        logger.warning(
                            "Failed to persist cache key %s to disk (%s); serving fresh data "
                            "without caching",
                            key,
                            exc,
                        )
                    return fresh, False, 0.0
                finally:
                    if holder and inflight.get(key) is holder[0]:
                        inflight.pop(key, None)

            task = asyncio.create_task(_run_fetch())
            entry = _InflightEntry(task=task)
            holder.append(entry)
            inflight[key] = entry

        entry.waiters += 1
        try:
            return await asyncio.shield(entry.task)
        finally:
            entry.waiters -= 1
            if entry.waiters == 0:
                if not entry.task.done():
                    entry.task.add_done_callback(_consume_task_exception)
                    entry.task.cancel()
                if inflight.get(key) is entry:
                    inflight.pop(key, None)


class TTLLRUCache(Generic[K, V]):
    """Bounded in-memory LRU cache with per-entry TTL and defensive deep-copy isolation."""

    def __init__(
        self,
        maxsize: int = 256,
        ttl_seconds: float = 900.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if maxsize < 1:
            raise ValueError("maxsize must be >= 1")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self.maxsize = maxsize
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._store: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def _purge_expired(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._store.items() if now >= exp]
        for k in expired:
            self._store.pop(k, None)

    def get(self, key: K) -> V | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if self._clock() >= expires_at:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return _clone_value(value)

    def set(self, key: K, value: V, ttl_seconds: float | None = None) -> None:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        if ttl <= 0:
            raise ValueError("ttl_seconds must be > 0")
        now = self._clock()
        self._store[key] = (now + ttl, _clone_value(value))
        self._store.move_to_end(key)
        if len(self._store) > self.maxsize:
            self._purge_expired(now)
            while len(self._store) > self.maxsize:
                self._store.popitem(last=False)

    def set_if_cacheable(
        self,
        key: K,
        value: V,
        *,
        cacheable_statuses: Collection[str] = ("ok", "not_found"),
        ttl_seconds: float | None = None,
    ) -> bool:
        """Cache value only if its status is in cacheable_statuses (never transient errors)."""
        status: object
        if isinstance(value, Mapping):
            status = value.get("status")
        else:
            status = getattr(value, "status", None)

        if isinstance(status, str) and status in cacheable_statuses:
            self.set(key, value, ttl_seconds=ttl_seconds)
            return True
        return False

    def clear(self) -> None:
        self._store.clear()

    def __len__(self) -> int:
        self._purge_expired(self._clock())
        return len(self._store)

    def __contains__(self, key: object) -> bool:
        if key not in self._store:
            return False
        typed_key = cast(K, key)
        expires_at, _ = self._store[typed_key]
        if self._clock() >= expires_at:
            self._store.pop(typed_key, None)
            return False
        return True


__all__ = [
    "DiskCache",
    "TTLLRUCache",
    "resolve_default_cache_dir",
]
