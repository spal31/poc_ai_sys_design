"""Logs adapter over simulator `logs.ndjson`. Searches are bounded and field-allowlisted."""

import json
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from tool_platform.adapters.file_cache import ParsedFileCache
from tool_platform.adapters.telemetry_source import TelemetryCatalog
from tool_platform.gateway.errors import TelemetryUnavailableError

MAX_DETAIL_CHARS = 200

MAX_DETAIL_CHARS = 200

ALLOWED_DETAIL_FIELDS: tuple[str, ...] = (
    "pool_size",
    "active_connections",
    "pending_requests",
    "timeout_ms",
    "db_acquire_ms",
    "duration_ms",
    "latency_ms",
    "status",
    "method",
    "path",
    "component",
    "operation",
    "exception",
)


@dataclass(frozen=True)
class LogRecord:
    timestamp: datetime
    service: str
    level: str
    message: str
    details: dict[str, str | int | float | bool]


def _parse(raw: dict[str, object]) -> LogRecord:
    details: dict[str, str | int | float | bool] = {}
    for name in ALLOWED_DETAIL_FIELDS:
        value = raw.get(name)
        if isinstance(value, str):
            details[name] = value[:MAX_DETAIL_CHARS]
        elif isinstance(value, (int, float, bool)):
            details[name] = value
    return LogRecord(
        timestamp=datetime.fromisoformat(str(raw["timestamp"]).replace("Z", "+00:00")),
        service=str(raw["service"]),
        level=str(raw["level"]),
        message=str(raw["message"]),
        details=details,
    )


def _load_records(path: Path) -> list[LogRecord]:
    """Runs in a worker thread."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        parsed = [_parse(json.loads(line)) for line in lines if line.strip()]
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise TelemetryUnavailableError("Telemetry is unavailable for this incident.") from err
    return sorted(parsed, key=lambda r: r.timestamp)


class LogsAdapter:
    def __init__(
        self, catalog: TelemetryCatalog, cache: ParsedFileCache[list[LogRecord]] | None = None
    ) -> None:
        self._catalog = catalog
        self._cache = cache or ParsedFileCache()

    async def search(
        self,
        incident_id: str,
        *,
        service: str,
        level: str | None,
        contains: str | None,
        window_minutes: int,
        limit: int,
    ) -> tuple[list[LogRecord], int]:
        """Return (most recent matches up to `limit`, total matches)."""
        records = await self._cache.get(
            f"logs:{incident_id}", self._catalog.logs_path(incident_id), _load_records
        )
        if not records:
            raise TelemetryUnavailableError("No log data for this incident.")
        start = bisect_left(
            records, records[-1].timestamp - timedelta(minutes=window_minutes), key=lambda r: r.timestamp
        )
        needle = None if contains is None else contains.lower()
        matches = [
            r
            for r in records[start:]
            if r.service == service
            and (level is None or r.level == level)
            and (needle is None or needle in r.message.lower())
        ]
        return matches[-limit:], len(matches)
