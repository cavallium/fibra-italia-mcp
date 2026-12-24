"""Atomic disk cache (with stale-if-error & single-flight coalescing) and bounded TTL LRU cache."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import logging
import math
import os
import re
import stat
import tempfile
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, TypeVar, cast
from weakref import WeakKeyDictionary

from pydantic import BaseModel

logger = logging.getLogger(__name__)

_VALID_KEY_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")

FileIdentity = tuple[int, int, int, int]

K = TypeVar("K")
V = TypeVar("V")
T = TypeVar("T")


def _stat_to_identity(stat_result: os.stat_result) -> FileIdentity:
    return (
        stat_result.st_mtime_ns,
        stat_result.st_size,
        stat_result.st_ino,
        stat_result.st_dev,
    )


def _validate_disk_ttl(ttl_seconds: float) -> None:
    if not math.isfinite(ttl_seconds):
        raise ValueError("ttl_seconds must be finite")


def resolve_default_cache_dir() -> Path:
    """Resolve the default cache directory honoring env overrides."""
    explicit = os.environ.get("FIBRA_ITALIA_CACHE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()

    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "fibra-italia-mcp"

    return Path.home() / ".cache" / "fibra-italia-mcp"


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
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
    task: asyncio.Task[tuple[bytes, bool, float, FileIdentity | None]]
    waiters: int = 0


class DiskCache:
    """Atomic flat-file disk cache with true single-flight task coalescing and stale-if-error."""

    def __init__(self, cache_dir: Path | str | None = None) -> None:
        if cache_dir is None or (isinstance(cache_dir, str) and not cache_dir.strip()):
            self.cache_dir: Path = resolve_default_cache_dir()
        else:
            self.cache_dir = Path(cache_dir).expanduser()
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

    def _resolve_key_path(self, key: str, *, reject_symlink: bool = True) -> Path:
        self._validate_key_name(key)

        base = self.cache_dir.resolve()
        leaf = base / key
        if leaf.parent != base:
            raise ValueError(f"Cache key escapes cache directory: {key!r}")
        if reject_symlink and leaf.is_symlink():
            raise ValueError(f"Refusing to follow symlink cache key: {key!r}")
        return leaf

    def _open_regular_read(
        self,
        key: str,
        ttl_seconds: float,
        *,
        only_if_fresh: bool,
    ) -> tuple[bytes, bool, float, FileIdentity] | None:
        """Open key without following symlinks, fstat once, and read bytes if needed."""
        self._validate_key_name(key)
        _validate_disk_ttl(ttl_seconds)
        if only_if_fresh and ttl_seconds <= 0:
            return None

        try:
            path = self._resolve_key_path(key, reject_symlink=False)
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            if nofollow == 0 and path.is_symlink():
                logger.warning(
                    "Refusing to read symlink cache key %s; treating as cache miss",
                    key,
                )
                return None
            fd = os.open(path, os.O_RDONLY | nofollow)
            try:
                file_obj = os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
            with file_obj as f:
                stat_result = os.fstat(f.fileno())
                if not stat.S_ISREG(stat_result.st_mode) or stat_result.st_size == 0:
                    logger.warning(
                        "Cache key %s is empty or not a regular file; treating as cache miss",
                        key,
                    )
                    return None
                age = max(0.0, time.time() - stat_result.st_mtime)
                is_stale = ttl_seconds <= 0 or age >= ttl_seconds
                if only_if_fresh and is_stale:
                    return None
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

        if not data:
            logger.warning(
                "Cache key %s returned empty payload; treating as cache miss",
                key,
            )
            return None

        return data, is_stale, age, _stat_to_identity(stat_result)

    def get_with_identity(
        self,
        key: str,
        ttl_seconds: float,
    ) -> tuple[bytes, bool, float, FileIdentity] | None:
        """Read cached bytes + atomic fstat FileIdentity from a single open descriptor."""
        return self._open_regular_read(key, ttl_seconds, only_if_fresh=False)

    def get(self, key: str, ttl_seconds: float) -> tuple[bytes, bool, float] | None:
        """Read cached bytes atomically from a single open descriptor without following symlinks."""
        result = self.get_with_identity(key, ttl_seconds)
        if result is None:
            return None
        return result[0], result[1], result[2]

    def _lstat_regular(self, key: str) -> os.stat_result | None:
        self._validate_key_name(key)
        try:
            path = self._resolve_key_path(key, reject_symlink=False)
            stat_result = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning(
                "Failed to stat cache key %s on disk (%s); treating as cache miss",
                key,
                exc,
            )
            return None
        if not stat.S_ISREG(stat_result.st_mode) or stat_result.st_size == 0:
            return None
        return stat_result

    def get_file_identity(self, key: str) -> FileIdentity | None:
        """Return (st_mtime_ns, st_size, st_ino, st_dev) without reading file contents."""
        stat_result = self._lstat_regular(key)
        return _stat_to_identity(stat_result) if stat_result is not None else None

    def get_mtime_and_size(self, key: str) -> tuple[float, int] | None:
        """Return (st_mtime, st_size) for a cached key without reading its contents."""
        stat_result = self._lstat_regular(key)
        if stat_result is None:
            return None
        return stat_result.st_mtime, stat_result.st_size

    def _unlink_if_identity(self, key: str, expected_identity: FileIdentity | None) -> None:
        """Unlink a corrupt cached file if its identity still matches expected_identity."""
        self._validate_key_name(key)
        try:
            path = self._resolve_key_path(key, reject_symlink=False)
            if expected_identity is not None:
                stat_result = os.lstat(path)
                if _stat_to_identity(stat_result) != expected_identity:
                    return
            os.unlink(path)
        except OSError:
            return

    def _put_atomic(self, key: str, data: bytes) -> tuple[Path, FileIdentity]:
        """Atomically write bytes and return (target_path, FileIdentity) from fstat."""
        self._validate_key_name(key)
        if not data:
            raise ValueError("Refusing to cache empty payload")
        self._ensure_dir()
        target = self._resolve_key_path(key)
        base = target.parent
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=base,
                prefix=f".{key}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(data)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
                identity = _stat_to_identity(os.fstat(tmp_file.fileno()))
            if getattr(os, "geteuid", None) is not None:
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
        return target, identity

    def put(self, key: str, data: bytes) -> Path:
        """Atomically write bytes to cache using a unique temp file and os.replace."""
        target, _ = self._put_atomic(key, data)
        return target

    def _persist_with_identity(self, key: str, data: bytes) -> FileIdentity | None:
        if type(self).put is DiskCache.put and "put" not in self.__dict__:
            _, identity = self._put_atomic(key, data)
            return identity
        self.put(key, data)
        return self.get_file_identity(key)

    async def _fetch_or_serve_stale(
        self,
        key: str,
        ttl_seconds: float,
        fetcher: Callable[[], Awaitable[bytes]],
    ) -> tuple[bytes, bool, float, FileIdentity | None]:
        fresh_check = await asyncio.to_thread(
            self._open_regular_read, key, ttl_seconds, only_if_fresh=True
        )
        if fresh_check is not None:
            return fresh_check[0], False, 0.0, fresh_check[3]

        try:
            fresh = await fetcher()
            if not fresh:
                raise ValueError(f"Refusing to cache empty payload for key {key!r}")
        except Exception as exc:
            stale = await asyncio.to_thread(self.get_with_identity, key, ttl_seconds)
            if stale is not None:
                logger.warning(
                    "Fetch failed for cache key %s (%s); serving stale data (age=%.1fs)",
                    key,
                    type(exc).__name__,
                    stale[2],
                )
                return stale[0], True, stale[2], stale[3]
            raise

        identity: FileIdentity | None = None
        try:
            identity = await asyncio.to_thread(self._persist_with_identity, key, fresh)
        except OSError as exc:
            logger.warning(
                "Failed to persist cache key %s to disk (%s); serving fresh data without caching",
                key,
                exc,
            )
        return fresh, False, 0.0, identity

    async def _get_or_fetch_with_identity(
        self,
        key: str,
        ttl_seconds: float,
        fetcher: Callable[[], Awaitable[bytes]],
    ) -> tuple[bytes, bool, float, FileIdentity | None]:
        """Single-flight get_or_fetch returning atomic FileIdentity alongside payload."""
        self._validate_key_name(key)
        _validate_disk_ttl(ttl_seconds)

        cached = await asyncio.to_thread(
            self._open_regular_read, key, ttl_seconds, only_if_fresh=True
        )
        if cached is not None:
            return cached[0], False, 0.0, cached[3]

        inflight = self._get_loop_inflight()
        entry = inflight.get(key)
        if entry is None or entry.task.done():
            holder: list[_InflightEntry] = []

            async def _run_fetch() -> tuple[bytes, bool, float, FileIdentity | None]:
                try:
                    return await self._fetch_or_serve_stale(key, ttl_seconds, fetcher)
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
        data, is_stale, stale_age, _ = await self._get_or_fetch_with_identity(
            key, ttl_seconds, fetcher
        )
        return data, is_stale, stale_age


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
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0 and finite")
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
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl_seconds must be > 0 and finite")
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


@dataclass
class _ParseInflightEntry(Generic[T]):
    task: asyncio.Task[T]
    waiters: int = 0


@dataclass(frozen=True, slots=True)
class _LoadedState(Generic[T]):
    digest: bytes
    value: T
    identity: FileIdentity | None
    expires_at: float
    version: int


class CachedDatasetLoader(Generic[T]):
    """Event-loop-safe disk-backed dataset loader with single-flight coalesced parsing."""

    def __init__(
        self,
        cache: DiskCache,
        key: str,
        ttl_seconds: float,
        parser: Callable[[bytes], T],
    ) -> None:
        DiskCache._validate_key_name(key)
        if not math.isfinite(ttl_seconds) or ttl_seconds < 0:
            raise ValueError("ttl_seconds must be >= 0 and finite")
        self._cache = cache
        self._key = key
        self._ttl_seconds = ttl_seconds
        self._parser = parser
        self._state: _LoadedState[T] | None = None
        self._version_seq: int = 0
        self._digest_cache: OrderedDict[bytes, T] = OrderedDict()
        self._inflight_parses: WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[bytes, _ParseInflightEntry[T]]
        ] = WeakKeyDictionary()

    def _get_loop_parses(self) -> dict[bytes, _ParseInflightEntry[T]]:
        """Return the per-digest parse coalescing map scoped to the running event loop."""
        loop = asyncio.get_running_loop()
        loop_map = self._inflight_parses.get(loop)
        if loop_map is None:
            loop_map = {}
            self._inflight_parses[loop] = loop_map
        return loop_map

    def _remember_parsed(self, digest: bytes, parsed: T) -> None:
        self._digest_cache[digest] = parsed
        self._digest_cache.move_to_end(digest)
        while len(self._digest_cache) > 2:
            self._digest_cache.popitem(last=False)

    async def _parse_coalesced(self, raw: bytes, digest: bytes) -> T:
        if digest in self._digest_cache:
            self._digest_cache.move_to_end(digest)
            return self._digest_cache[digest]

        loop_parses = self._get_loop_parses()
        entry = loop_parses.get(digest)
        if entry is None or entry.task.done():
            holder: list[_ParseInflightEntry[T]] = []

            async def _run_parse() -> T:
                try:
                    parsed = await asyncio.to_thread(self._parser, raw)
                    self._remember_parsed(digest, parsed)
                    return parsed
                finally:
                    if holder and loop_parses.get(digest) is holder[0]:
                        loop_parses.pop(digest, None)

            task = asyncio.create_task(_run_parse())
            entry = _ParseInflightEntry(task=task)
            holder.append(entry)
            loop_parses[digest] = entry

        entry.waiters += 1
        try:
            return await asyncio.shield(entry.task)
        finally:
            entry.waiters -= 1
            if entry.waiters == 0:
                if not entry.task.done():
                    entry.task.add_done_callback(_consume_task_exception)
                    entry.task.cancel()
                if loop_parses.get(digest) is entry:
                    loop_parses.pop(digest, None)

    async def _resolve_parsed(self, raw_bytes: bytes, digest: bytes) -> T:
        state = self._state
        if state is not None and state.digest == digest:
            return state.value
        return await self._parse_coalesced(raw_bytes, digest)

    async def _fetch_with_validation(
        self,
        fetcher: Callable[[], Awaitable[bytes]],
    ) -> tuple[bytes, bool, float, FileIdentity | None, bool]:
        fetched_fresh = False

        async def _validated_fetcher() -> bytes:
            nonlocal fetched_fresh
            raw = await fetcher()
            if not raw:
                raise ValueError(f"Refusing to cache empty payload for key {self._key!r}")
            parsed = await asyncio.to_thread(self._parser, raw)
            digest = hashlib.sha256(raw).digest()
            self._remember_parsed(digest, parsed)
            fetched_fresh = True
            return raw

        raw_bytes, is_stale, stale_age, identity = await self._cache._get_or_fetch_with_identity(
            self._key,
            self._ttl_seconds,
            _validated_fetcher,
        )
        return raw_bytes, is_stale, stale_age, identity, fetched_fresh

    def _commit_state(
        self,
        *,
        digest: bytes,
        parsed: T,
        is_stale: bool,
        identity: FileIdentity | None,
        version: int,
    ) -> None:
        if self._state is not None and version < self._state.version:
            return
        if not is_stale and identity is not None:
            mtime_sec = identity[0] / 1_000_000_000.0
            remaining = max(0.0, self._ttl_seconds - max(0.0, time.time() - mtime_sec))
            self._state = _LoadedState(
                digest=digest,
                value=parsed,
                identity=identity,
                expires_at=time.monotonic() + remaining,
                version=version,
            )
            return
        self._state = _LoadedState(
            digest=digest,
            value=parsed,
            identity=None,
            expires_at=0.0,
            version=version,
        )

    async def load(
        self,
        fetcher: Callable[[], Awaitable[bytes]],
    ) -> tuple[T, bool, float]:
        """Return (parsed_dataset, is_stale, stale_age_seconds) with zero-read warm hits."""
        state = self._state
        if state is not None and state.identity is not None and time.monotonic() < state.expires_at:
            current_identity = await asyncio.to_thread(self._cache.get_file_identity, self._key)
            if current_identity == state.identity:
                return state.value, False, 0.0

        raw_bytes, is_stale, stale_age, identity, fetched_fresh = await self._fetch_with_validation(
            fetcher
        )
        self._version_seq += 1
        op_version = self._version_seq
        digest = hashlib.sha256(raw_bytes).digest()

        try:
            parsed = await self._resolve_parsed(raw_bytes, digest)
        except Exception as exc:
            if is_stale or fetched_fresh:
                raise
            logger.warning(
                "Cached dataset %s failed to parse (%s); invalidating corrupt file and retrying",
                self._key,
                exc,
            )
            await asyncio.to_thread(self._cache._unlink_if_identity, self._key, identity)
            if self._state is not None and self._state.identity == identity:
                self._state = None
            raw_bytes, is_stale, stale_age, identity, _ = await self._fetch_with_validation(fetcher)
            self._version_seq += 1
            op_version = self._version_seq
            digest = hashlib.sha256(raw_bytes).digest()
            parsed = await self._resolve_parsed(raw_bytes, digest)

        self._commit_state(
            digest=digest,
            parsed=parsed,
            is_stale=is_stale,
            identity=identity,
            version=op_version,
        )
        return parsed, is_stale, stale_age


__all__ = [
    "CachedDatasetLoader",
    "DiskCache",
    "FileIdentity",
    "TTLLRUCache",
    "resolve_default_cache_dir",
]
