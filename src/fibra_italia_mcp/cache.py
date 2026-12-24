"""Atomic disk cache (with stale-if-error & single-flight coalescing) and bounded TTL LRU cache."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import tempfile
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Generic, TypeVar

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


@dataclass
class _InflightEntry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    refcount: int = 0


class DiskCache:
    """Atomic flat-file disk cache with refcounted single-flight and stale-if-error."""

    def __init__(self, cache_dir: Path | str | None = None) -> None:
        self.cache_dir: Path = (
            Path(cache_dir).expanduser()
            if cache_dir is not None
            else resolve_default_cache_dir()
        )
        self._inflight: dict[str, _InflightEntry] = {}

    def _ensure_dir(self) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.cache_dir, 0o700)
        return self.cache_dir

    def _resolve_key_path(self, key: str) -> Path:
        if (
            not key
            or key in {".", ".."}
            or ".." in key
            or not _VALID_KEY_RE.fullmatch(key)
        ):
            raise ValueError(f"Invalid cache key: {key!r}")

        base = self.cache_dir.resolve()
        candidate = (base / key).resolve()
        if candidate.parent != base:
            raise ValueError(f"Cache key escapes cache directory: {key!r}")
        return candidate

    def get(self, key: str, ttl_seconds: float) -> tuple[bytes, bool, float] | None:
        """Read cached bytes if present, returning (data, is_stale, age_seconds)."""
        path = self._resolve_key_path(key)
        try:
            stat_result = path.stat()
            data = path.read_bytes()
        except FileNotFoundError:
            return None

        age = max(0.0, time.time() - stat_result.st_mtime)
        is_stale = age > ttl_seconds
        return data, is_stale, age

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
        """Return fresh cached bytes or coalesce a single fetch with stale-if-error fallback.

        Returns:
            (data, is_stale, stale_age_seconds) where stale_age_seconds is 0.0 when fresh.
        """
        # Validate key immediately before any I/O or lock allocation
        self._resolve_key_path(key)

        cached = self.get(key, ttl_seconds)
        if cached is not None and not cached[1]:
            return cached[0], False, 0.0

        entry = self._inflight.get(key)
        if entry is None:
            entry = _InflightEntry()
            self._inflight[key] = entry
        entry.refcount += 1

        try:
            async with entry.lock:
                # Double-check after acquiring lock in case another waiter refreshed the cache
                cached = self.get(key, ttl_seconds)
                if cached is not None and not cached[1]:
                    return cached[0], False, 0.0

                try:
                    fresh = await fetcher()
                except Exception as exc:
                    stale = self.get(key, ttl_seconds)
                    if stale is not None:
                        logger.warning(
                            "Fetch failed for cache key %s (%s); serving stale data (age=%.1fs)",
                            key,
                            type(exc).__name__,
                            stale[2],
                        )
                        return stale[0], True, stale[2]
                    raise

                self.put(key, fresh)
                return fresh, False, 0.0
        finally:
            entry.refcount -= 1
            if entry.refcount == 0:
                self._inflight.pop(key, None)


class TTLLRUCache(Generic[K, V]):
    """Bounded in-memory LRU cache with per-entry TTL and zero per-key lock registry."""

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

    def get(self, key: K) -> V | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if self._clock() >= expires_at:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return value

    def set(self, key: K, value: V, ttl_seconds: float | None = None) -> None:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        expires_at = self._clock() + ttl
        self._store[key] = (expires_at, value)
        self._store.move_to_end(key)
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
        now = self._clock()
        expired = [k for k, (exp, _) in self._store.items() if now >= exp]
        for k in expired:
            self._store.pop(k, None)
        return len(self._store)

    def __contains__(self, key: object) -> bool:
        entry = self._store.get(key)  # type: ignore[arg-type]
        if entry is None:
            return False
        if self._clock() >= entry[0]:
            self._store.pop(key, None)  # type: ignore[arg-type]
            return False
        return True


__all__ = [
    "DiskCache",
    "TTLLRUCache",
    "resolve_default_cache_dir",
]
