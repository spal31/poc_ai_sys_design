"""Metrics adapter over simulator `metrics.json` (Prometheus matrix format)."""

import json
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tool_platform.adapters.file_cache import ParsedFileCache
from tool_platform.adapters.telemetry_source import TelemetryCatalog
from tool_platform.gateway.errors import TelemetryUnavailableError

ALLOWED_METRICS: tuple[str, ...] = (
    "api_p95_latency_ms",
    "api_requests_per_second",
    "http_5xx_rate_percent",
    "db_pool_utilization_percent",
    "db_active_connections",
    "db_pool_pending_requests",
    "db_cpu_utilization_percent",
    "redis_memory_utilization_percent",
    "redis_memory_used_mb",
    "redis_cache_hit_ratio_percent",
    "redis_evicted_keys_total",
    "redis_latency_ms",
)

DB_POOL_METRICS: tuple[str, ...] = (
    "db_pool_utilization_percent",
    "db_active_connections",
    "db_pool_pending_requests",
)


@dataclass(frozen=True)
class SeriesStats:
    metric: str
    service: str
    points: int
    latest: float
    minimum: float
    maximum: float
    average: float
    maximum_at: datetime
    window_start: datetime
    window_end: datetime
    sampled: tuple[tuple[datetime, float], ...]


_Series = tuple[list[datetime], list[float]]
_Index = dict[tuple[str, str], _Series]


def _build_index(path: Path) -> _Index:
    """Runs in a worker thread: parse once and convert timestamps once."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        index: _Index = {}
        for series in document["data"]["result"]:
            labels = series["metric"]
            times = [datetime.fromtimestamp(int(ts), UTC) for ts, _ in series["values"]]
            values = [float(value) for _, value in series["values"]]
            index[(labels["__name__"], labels["service"])] = (times, values)
        return index
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise TelemetryUnavailableError("Telemetry is unavailable for this incident.") from err


class MetricsAdapter:
    def __init__(self, catalog: TelemetryCatalog, cache: ParsedFileCache[_Index] | None = None) -> None:
        self._catalog = catalog
        self._cache = cache or ParsedFileCache()

    async def stats(
        self, incident_id: str, *, metric: str, service: str, window_minutes: int, max_points: int
    ) -> SeriesStats:
        index = await self._cache.get(
            f"metrics:{incident_id}", self._catalog.metrics_path(incident_id), _build_index
        )
        series = index.get((metric, service))
        if series is None or not series[0]:
            raise TelemetryUnavailableError("No data for this metric and service.")
        times, values = series
        end = times[-1]  # simulator data has no wall clock; anchor to its last sample
        start = bisect_left(times, end - timedelta(minutes=window_minutes))
        window_times, window_values = times[start:], values[start:]
        peak_index = max(range(len(window_values)), key=window_values.__getitem__)
        step = max(1, len(window_values) // max_points)
        return SeriesStats(
            metric=metric,
            service=service,
            points=len(window_values),
            latest=window_values[-1],
            minimum=min(window_values),
            maximum=window_values[peak_index],
            average=sum(window_values) / len(window_values),
            maximum_at=window_times[peak_index],
            window_start=window_times[0],
            window_end=end,
            sampled=tuple(zip(window_times[::step], window_values[::step], strict=True))[:max_points],
        )
