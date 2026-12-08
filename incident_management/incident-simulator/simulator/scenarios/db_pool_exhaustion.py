"""Scenario 1: database connection pool exhaustion in payment-service.

The daily settlement batch job starts at the beginning of the ramp. It shares payment-service's
10-connection pool and runs heavy queries, so postgres CPU climbs, queries slow down, connections
are held longer, the pool saturates, and online requests time out after acquire_timeout_ms.
"""

import random

from simulator.configs import lookup
from simulator.metrics import MetricSpec, Sample
from simulator.scenarios.base import LogEmitter, Scenario, metric_catalog, poisson_count
from simulator.timeline import BASELINE, Timeline, iso

SLOW_QUERIES = [
    ("settlement-batch", "SELECT merchant_id, sum(amount) FROM payments WHERE status = 'CAPTURED' "
                         "AND captured_at >= $1 AND captured_at < $2 GROUP BY merchant_id"),
    ("settlement-batch", "UPDATE payments SET settlement_id = $1 WHERE merchant_id = $2 AND settlement_id IS NULL"),
    ("payment-service", "INSERT INTO payments (id, customer_id, merchant_id, amount, currency, status) "
                        "VALUES ($1, $2, $3, $4, $5, $6)"),
    ("payment-service", "SELECT * FROM customers WHERE id = $1"),
]


class DbPoolExhaustion(Scenario):
    name = "db-pool-exhaustion"
    title = "Database connection pool exhaustion"
    alert = "payment-api p95 latency and 5xx rate above SLO"
    default_start = "2026-12-08T10:00:00Z"
    default_baseline_minutes = 25
    default_ramp_minutes = 5

    def __init__(self, cfg):
        super().__init__(cfg)
        ps = cfg.payment_service
        self.pool_size = lookup(ps, "database.pool.max_connections")
        self.acquire_timeout_ms = lookup(ps, "database.pool.acquire_timeout_ms")
        self.batch_parallelism = lookup(ps, "jobs.settlement_batch.parallelism")

    def metric_specs(self) -> list[MetricSpec]:
        return metric_catalog(self.cfg, {
            "api_p95_latency_ms": {"incident": 3500, "delay": 0.2},
            "http_5xx_rate_percent": {"incident": 18.0, "delay": 0.4},
            "api_requests_per_second": {"incident": 135, "delay": 0.3},  # client retries
            "db_active_connections": {"incident": self.pool_size},
            "db_pool_pending_requests": {"incident": 48, "delay": 0.2},
            "db_cpu_utilization_percent": {"incident": 85},
        })

    def generate_logs(self, timeline: Timeline, series: dict[str, list[Sample]], rng: random.Random) -> list[dict]:
        em = LogEmitter(rng, timeline.step)
        ticks = timeline.ticks()
        batch_started = False
        for i, t in enumerate(ticks):
            v = {name: s[i][1] for name, s in series.items()}
            phase = timeline.phase(t)
            pending = v["db_pool_pending_requests"]
            pool_saturated = phase != BASELINE and pending > 0

            if not batch_started and t >= timeline.ramp_start:
                batch_started = True
                em.emit(t, {
                    "service": "payment-service", "level": "INFO", "component": "scheduler",
                    "message": "Scheduled job started", "job": "settlement_batch",
                    "parallelism": self.batch_parallelism, "connection_pool": "shared",
                }, at=timeline.ramp_start)
            if batch_started and i % 8 == 0:
                em.emit(t, {
                    "service": "payment-service", "level": "INFO", "component": "scheduler",
                    "message": "Settlement batch progress", "job": "settlement_batch",
                    "merchants_processed": rng.randint(150, 400) * (i // 8),
                })

            # Sampled successful traffic.
            for _ in range(poisson_count(4.0, rng)):
                em.api_success(t, v["api_p95_latency_ms"])
            for _ in range(poisson_count(3.0, rng)):
                wait = rng.uniform(0.5, 4.0) + pending / 48 * self.acquire_timeout_ms * rng.uniform(0.4, 0.95)
                em.emit(t, {
                    "service": "payment-service", "level": "INFO", "message": "Payment authorized",
                    "payment_id": em.payment_id(),
                    "duration_ms": round(v["api_p95_latency_ms"] * rng.uniform(0.3, 0.9), 1),
                    "db_acquire_ms": round(min(wait, self.acquire_timeout_ms - 1), 1),
                })
            if rng.random() < 0.3:
                em.emit(t, {
                    "service": "payment-service", "level": "INFO", "component": "redis-cache",
                    "message": "Cache hit", "operation": "GET",
                    "key": f"customer:profile:{rng.randint(100000, 999999)}",
                    "latency_ms": round(rng.uniform(0.6, 2.5), 2),
                })

            # Pool pressure warnings before and during exhaustion.
            if pool_saturated and v["db_pool_utilization_percent"] >= 80:
                for _ in range(poisson_count(2.0, rng)):
                    em.emit(t, {
                        "service": "payment-service", "level": "WARN", "component": "db-pool",
                        "message": "Connection pool near capacity", "pool_size": self.pool_size,
                        "active_connections": int(v["db_active_connections"]),
                        "pending_requests": int(pending),
                    })

            # Errors: unrelated background noise while healthy, pool exhaustion once saturated.
            errors = poisson_count(v["http_5xx_rate_percent"] * 1.5, rng)
            for _ in range(errors):
                if not pool_saturated:
                    em.background_error(t)
                    continue
                em.emit(t, {
                    "service": "payment-service", "level": "ERROR",
                    "exception": "ConnectionPoolExhausted",
                    "message": "Unable to acquire database connection",
                    "timeout_ms": self.acquire_timeout_ms,
                    "pool_size": self.pool_size,
                    "active_connections": self.pool_size,
                })
                if rng.random() < 0.6:
                    em.api_failure(t, 503, self.acquire_timeout_ms + rng.uniform(20, 400),
                                   "payment-service returned UNAVAILABLE")

            # Postgres slow-query log (log_min_duration_statement = 1000ms) as CPU climbs.
            cpu = v["db_cpu_utilization_percent"]
            if cpu > 50:
                for _ in range(poisson_count((cpu - 40) / 15, rng)):
                    app, query = rng.choice(SLOW_QUERIES)
                    duration = rng.uniform(1000, 1000 + (cpu - 40) * 80)
                    em.emit(t, {
                        "service": "postgres", "level": "WARN", "message": f"duration: {duration:.3f} ms",
                        "duration_ms": round(duration, 3), "statement": query,
                        "database": "payments", "user": "payment_svc", "application_name": app,
                    })
            if i % 20 == 0:  # checkpoint_timeout = 5min at 15s steps
                em.emit(t, {
                    "service": "postgres", "level": "INFO", "message": "checkpoint complete",
                    "buffers_written": rng.randint(800, 2400), "write_s": round(rng.uniform(20, 28), 3),
                })
        return em.records()

    def ground_truth(self, timeline: Timeline) -> dict:
        pg = self.cfg.postgres
        pg_max = lookup(pg, "postgres.connections.max_connections")
        pg_reserved = lookup(pg, "postgres.connections.superuser_reserved_connections")
        return {
            "scenario": self.name,
            "incident_type": "db-connection-pool-exhaustion",
            "trigger": {
                "time": iso(timeline.ramp_start),
                "event": "settlement_batch job started and took connections from the shared request pool",
                "evidence": "payment-service log 'Scheduled job started' (job=settlement_batch)",
            },
            "root_cause": {
                "service": "payment-service",
                "component": "database connection pool",
                "summary": (
                    f"payment-service's connection pool (max_connections={self.pool_size}) is far too small for "
                    f"{lookup(self.cfg.payment_service, 'server.worker_threads')} worker threads plus a settlement "
                    f"batch with parallelism {self.batch_parallelism} that shares the same pool. With the batch "
                    f"running, every connection is held by slow batch queries and online requests time out after "
                    f"{self.acquire_timeout_ms}ms with ConnectionPoolExhausted."
                ),
                "config_refs": [
                    "configs/payment-service.yaml: database.pool.max_connections",
                    "configs/payment-service.yaml: jobs.settlement_batch.uses_request_pool",
                ],
            },
            "contributing_factors": [
                "No statement timeout (payment-service database.statement_timeout_ms=0, postgres "
                "timeouts.statement_timeout=0), so slow batch queries hold connections indefinitely.",
                "Postgres CPU rose from ~25% to ~85% under the batch workload, slowing every query.",
            ],
            "propagation": ["postgres (CPU/slow queries)", "payment-service (pool exhausted)", "payment-api (5xx, latency)"],
            "key_evidence": {
                "metrics": ["db_pool_utilization_percent", "db_active_connections", "db_pool_pending_requests",
                            "db_cpu_utilization_percent", "api_p95_latency_ms", "http_5xx_rate_percent"],
                "logs": ["exception:ConnectionPoolExhausted", "message:'Connection pool near capacity'",
                         "postgres slow query logs from application_name=settlement-batch"],
            },
            "red_herrings": [
                "Redis metrics stay healthy (hit ratio ~95%, latency ~2ms).",
                "Postgres max_connections=100 is not the limit; the client-side pool is.",
                "Background CardNetworkTimeout errors exist at the same low rate before the incident.",
            ],
            "expected_runbooks": ["db-connection-exhaustion", "high-api-latency", "high-5xx-error-rate",
                                  "postgres-slow-queries"],
            "expected_remediation": [
                {"file": "configs/payment-service.yaml", "key": "jobs.settlement_batch.uses_request_pool",
                 "current": lookup(self.cfg.payment_service, "jobs.settlement_batch.uses_request_pool"),
                 "proposed": False,
                 "rationale": "Give the batch its own small pool so it cannot starve online traffic."},
                {"file": "configs/payment-service.yaml", "key": "database.pool.max_connections",
                 "current": self.pool_size, "proposed": 30,
                 "rationale": f"Size for peak concurrency; stays well within postgres max_connections "
                              f"({pg_max}) minus reserved ({pg_reserved})."},
                {"file": "configs/payment-service.yaml", "key": "database.statement_timeout_ms",
                 "current": lookup(self.cfg.payment_service, "database.statement_timeout_ms"), "proposed": 2000,
                 "rationale": "Bound how long one query can hold a connection."},
            ],
        }
