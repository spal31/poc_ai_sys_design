"""Bounded, single-flight, change-aware cache for parsed telemetry files."""

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Generic, TypeVar

from tool_platform.gateway.errors import TelemetryUnavailableError

T = TypeVar("T")

DEFAULT_MAX_ENTRIES = 8
MAX_FILE_BYTES = 100 * 1024 * 1024


class ParsedFileCache(Generic[T]):
    """Parses each file off the event loop, once per change, with LRU eviction.

    * Parsing runs in a worker thread, so it neither blocks the loop nor defeats
      the gateway's tool timeout.
    * Concurrent first calls for one key share a single parse (per-key lock).
    * The (mtime, size) signature invalidates entries when a live file grows.
    """

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        self._max_entries = max_entries
        self._entries: OrderedDict[str, tuple[tuple[int, int], T]] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, key: str, path: Path, loader: Callable[[Path], T]) -> T:
        stat = path.stat()
        if stat.st_size > MAX_FILE_BYTES:
            raise TelemetryUnavailableError("Telemetry file is too large to load.")
        signature = (stat.st_mtime_ns, stat.st_size)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._entries.get(key)
            if cached is not None and cached[0] == signature:
                self._entries.move_to_end(key)
                return cached[1]
            value = await asyncio.to_thread(loader, path)
            self._entries[key] = (signature, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                evicted, _ = self._entries.popitem(last=False)
                self._locks.pop(evicted, None)
            return value
