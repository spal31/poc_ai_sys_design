"""Shared scenario machinery: the metric catalog, log emission helpers, and the Scenario interface."""

import dataclasses
import random
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import ClassVar

from simulator.configs import SystemConfigs, lookup, size_to_mb
from simulator.metrics import MetricSpec, Sample
from simulator.timeline import Timeline, iso

API = {"service": "payment-api", "instance": "payment-api:9102", "job": "payment-api"}
SVC = {"service": "payment-service", "instance": "payment-service:9103", "job": "payment-service"}
PG = {"service": "postgres", "instance": "postgres:9187", "job": "postgres-exporter"}
REDIS = {"service": "redis", "instance": "redis:9121", "job": "redis-exporter"}


def metric_catalog(cfg: SystemConfigs, overrides: dict[str, dict]) -> list[MetricSpec]:
    """Every metric the system exposes, at healthy values.

    Scenarios pass `overrides` (metric name -> MetricSpec fields) to make some metrics degrade.
    Metrics that are not overridden stay healthy, which gives RCA agents signals to rule out.
    """
    pool_size = lookup(cfg.payment_service, "database.pool.max_connections")
    maxmemory_mb = size_to_mb(lookup(cfg.redis, "redis.memory.maxmemory"))

    def healthy(name, help, labels, baseline, **kw) -> MetricSpec:
        return MetricSpec(name=name, help=help, labels=labels, baseline=baseline, incident=baseline, **kw)

    catalog = [
        healthy("api_p95_latency_ms", "p95 request latency at the API edge in milliseconds",
                API, 200, noise=0.05, decimals=1),
        healthy("api_requests_per_second", "Requests per second served by the API edge",
                API, 120, noise=0.04, decimals=1),
        healthy("http_5xx_rate_percent", "Share of API responses with a 5xx status, in percent",
                API, 0.1, noise=0.1, hi=100),
        healthy("db_active_connections", "Database connections currently checked out of the pool",
                SVC, 4, noise=0.06, integer=True, hi=pool_size),
        healthy("db_pool_utilization_percent", "Checked-out connections as a percent of pool size",
                SVC, 40, decimals=1, derive=lambda v: v["db_active_connections"] / pool_size * 100),
        healthy("db_pool_pending_requests", "Threads waiting to acquire a database connection",
                SVC, 0, noise=0.1, integer=True),
        healthy("db_cpu_utilization_percent", "PostgreSQL host CPU utilization in percent",
                PG, 25, noise=0.05, decimals=1, hi=100),
        healthy("redis_memory_used_mb", "Memory used by Redis in megabytes",
                REDIS, 200, noise=0.005, decimals=1, hi=maxmemory_mb),
        healthy("redis_memory_utilization_percent", "Redis used memory as a percent of maxmemory",
                REDIS, 0, decimals=1, derive=lambda v: v["redis_memory_used_mb"] / maxmemory_mb * 100),
        healthy("redis_cache_hit_ratio_percent", "Keyspace hits / (hits + misses) in percent",
                REDIS, 95, noise=0.01, decimals=1, hi=100),
        healthy("redis_evicted_keys_total", "Keys evicted because of the maxmemory limit",
                REDIS, 0, type="counter", integer=True, shape="linear"),
        healthy("redis_latency_ms", "Average Redis command latency in milliseconds",
                REDIS, 2, noise=0.1),
    ]
    known = {s.name for s in catalog}
    unknown = set(overrides) - known
    if unknown:
        raise KeyError(f"overrides for unknown metrics: {sorted(unknown)}")
    return [dataclasses.replace(s, **overrides.get(s.name, {})) for s in catalog]


def poisson_count(expected: float, rng: random.Random) -> int:
    """Integer count whose mean is `expected` (floor plus a Bernoulli on the fraction)."""
    whole = int(expected)
    return whole + (1 if rng.random() < expected - whole else 0)


class LogEmitter:
    """Collects log records at jittered times within a tick and returns them time-ordered."""

    def __init__(self, rng: random.Random, step: timedelta):
        self.rng = rng
        self.step_ms = int(step.total_seconds() * 1000)
        self._records: list[tuple[datetime, int, dict]] = []

    def emit(self, tick: datetime, record: dict, at: datetime | None = None) -> None:
        t = at or tick + timedelta(milliseconds=self.rng.randrange(self.step_ms))
        self._records.append((t, len(self._records), record))

    def records(self) -> list[dict]:
        return [{"timestamp": iso(t, millis=True), **r} for t, _, r in sorted(self._records, key=lambda x: x[:2])]

    # --- helpers shared by scenarios ---------------------------------------------------------

    def request_id(self) -> str:
        return f"req-{self.rng.getrandbits(48):012x}"

    def payment_id(self) -> str:
        return f"pay_{self.rng.getrandbits(40):010x}"

    def api_success(self, tick: datetime, p95_ms: float) -> None:
        self.emit(tick, {
            "service": "payment-api", "level": "INFO", "message": "HTTP request completed",
            "method": "POST", "path": "/v1/payments", "status": 201,
            "duration_ms": round(p95_ms * self.rng.uniform(0.35, 1.0), 1),
            "request_id": self.request_id(),
        })

    def api_failure(self, tick: datetime, status: int, duration_ms: float, error: str) -> None:
        self.emit(tick, {
            "service": "payment-api", "level": "ERROR", "message": "Upstream request failed",
            "method": "POST", "path": "/v1/payments", "status": status,
            "duration_ms": round(duration_ms, 1), "upstream": "payment-service",
            "error": error, "request_id": self.request_id(),
        })

    def background_error(self, tick: datetime) -> None:
        """The low-rate, unrelated error noise every healthy system has."""
        self.emit(tick, {
            "service": "payment-service", "level": "ERROR", "exception": "CardNetworkTimeout",
            "message": "Card network authorization timed out", "timeout_ms": 2000,
            "payment_id": self.payment_id(),
        })


class Scenario(ABC):
    name: ClassVar[str]
    title: ClassVar[str]
    # Neutral, symptom-level description. It must not reveal the root cause (that goes in ground_truth).
    alert: ClassVar[str]
    default_start: ClassVar[str]
    default_baseline_minutes: ClassVar[int]
    default_ramp_minutes: ClassVar[int]

    def __init__(self, cfg: SystemConfigs):
        self.cfg = cfg

    @abstractmethod
    def metric_specs(self) -> list[MetricSpec]: ...

    @abstractmethod
    def generate_logs(self, timeline: Timeline, series: dict[str, list[Sample]], rng: random.Random) -> list[dict]: ...

    @abstractmethod
    def ground_truth(self, timeline: Timeline) -> dict: ...
