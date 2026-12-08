"""Scenario 2: Redis memory exhaustion.

A daily customer-profile cache warm-up starts at the beginning of the ramp and writes profiles with
no TTL. With maxmemory-policy volatile-lru only keys that have a TTL (sessions, idempotency keys)
can be evicted, so evictions climb and the hit ratio drops. When nothing evictable is left,
writes fail with "OOM command not allowed". Cache-aside writes are logged and skipped; mandatory
idempotency-key writes fail the payment.
"""

import random

from simulator.configs import lookup, size_to_mb
from simulator.metrics import MetricSpec, Sample
from simulator.scenarios.base import LogEmitter, Scenario, metric_catalog, poisson_count
from simulator.timeline import BASELINE, Timeline, iso

OOM = "OOM command not allowed"
LATENCY_WARN_MS = 20


class RedisMemoryExhaustion(Scenario):
    name = "redis-memory-exhaustion"
    title = "Redis memory exhaustion"
    alert = "payment-api p95 latency above SLO"
    default_start = "2026-12-08T11:00:00Z"
    default_baseline_minutes = 20
    default_ramp_minutes = 10

    def __init__(self, cfg):
        super().__init__(cfg)
        self.maxmemory_mb = size_to_mb(lookup(cfg.redis, "redis.memory.maxmemory"))
        self.policy = lookup(cfg.redis, "redis.memory.maxmemory-policy")
        ks = lookup(cfg.payment_service, "cache.keyspaces")
        self.profile_prefix = ks["customer_profile"]["key_prefix"]
        self.profile_ttl = ks["customer_profile"]["ttl_seconds"]
        self.prewarm_batch = ks["customer_profile"]["prewarm"]["batch_size"]
        self.idem_prefix = ks["idempotency"]["key_prefix"]

    def metric_specs(self) -> list[MetricSpec]:
        return metric_catalog(self.cfg, {
            "api_p95_latency_ms": {"baseline": 180, "incident": 900, "delay": 0.4},
            "http_5xx_rate_percent": {"incident": 1.2, "delay": 0.6},
            "db_active_connections": {"incident": 6, "delay": 0.3},     # cache misses fall back to postgres
            "db_cpu_utilization_percent": {"incident": 42, "delay": 0.3},
            "redis_memory_used_mb": {"incident": self.maxmemory_mb, "shape": "linear"},
            "redis_cache_hit_ratio_percent": {"incident": 65, "delay": 0.3},
            "redis_evicted_keys_total": {"incident": 25000, "delay": 0.25},
            "redis_latency_ms": {"incident": 80, "delay": 0.4},
        })

    def _profile_key(self, rng: random.Random) -> str:
        return f"{self.profile_prefix}{rng.randint(100000, 999999)}"

    def generate_logs(self, timeline: Timeline, series: dict[str, list[Sample]], rng: random.Random) -> list[dict]:
        em = LogEmitter(rng, timeline.step)
        prewarm_state = "idle"
        for i, t in enumerate(timeline.ticks()):
            v = {name: s[i][1] for name, s in series.items()}
            phase = timeline.phase(t)
            memory_full = v["redis_memory_utilization_percent"] >= 98.0
            redis_latency = v["redis_latency_ms"]

            # Cache warm-up job: starts at the ramp, writes until memory is full.
            if prewarm_state == "idle" and t >= timeline.ramp_start:
                prewarm_state = "running"
                em.emit(t, {
                    "service": "payment-service", "level": "INFO", "component": "cache-prewarm",
                    "message": "Customer profile cache warm-up started",
                    "keyspace": self.profile_prefix, "batch_size": self.prewarm_batch,
                    "ttl_seconds": self.profile_ttl,
                }, at=timeline.ramp_start)
            if prewarm_state == "running":
                if memory_full:
                    prewarm_state = "failed"
                    em.emit(t, {
                        "service": "payment-service", "level": "ERROR", "component": "cache-prewarm",
                        "message": "Customer profile cache warm-up aborted", "error": OOM,
                        "operation": "SET", "key": self._profile_key(rng),
                    })
                else:
                    em.emit(t, {
                        "service": "payment-service", "level": "INFO", "component": "cache-prewarm",
                        "message": "Warm-up batch written", "keys_written": self.prewarm_batch,
                    })

            for _ in range(poisson_count(4.0, rng)):
                em.api_success(t, v["api_p95_latency_ms"])

            # Normal cache-aside reads; misses load from postgres and write back.
            for _ in range(poisson_count(4.0, rng)):
                key = self._profile_key(rng)
                latency = round(redis_latency * rng.uniform(0.4, 1.2), 2)
                if rng.random() * 100 < v["redis_cache_hit_ratio_percent"]:
                    em.emit(t, {"service": "payment-service", "level": "INFO", "component": "redis-cache",
                                "message": "Cache hit", "operation": "GET", "key": key, "latency_ms": latency})
                    continue
                em.emit(t, {"service": "payment-service", "level": "INFO", "component": "redis-cache",
                            "message": "Cache miss, loaded from database", "operation": "GET", "key": key,
                            "latency_ms": latency})
                if not memory_full:
                    em.emit(t, {"service": "payment-service", "level": "INFO", "component": "redis-cache",
                                "message": "Cache write succeeded", "operation": "SET", "key": key})

            if redis_latency > LATENCY_WARN_MS:
                for _ in range(poisson_count(1.5, rng)):
                    em.emit(t, {
                        "service": "payment-service", "level": "WARN", "component": "redis-cache",
                        "message": "Redis command latency above threshold", "operation": "GET",
                        "latency_ms": round(redis_latency * rng.uniform(0.8, 1.6), 2),
                        "threshold_ms": LATENCY_WARN_MS,
                    })

            if memory_full:
                # Cache-aside write-backs rejected (write_failure_policy: log_and_continue).
                for _ in range(poisson_count((100 - v["redis_cache_hit_ratio_percent"]) * 0.7, rng)):
                    em.emit(t, {
                        "service": "payment-service", "level": "WARN", "component": "redis-cache",
                        "message": "Redis cache write failed", "error": OOM,
                        "operation": "SET", "key": self._profile_key(rng),
                    })

            # 5xx: unrelated background noise while healthy, idempotency-key write failures once full.
            for _ in range(poisson_count(v["http_5xx_rate_percent"] * (4.0 if memory_full else 1.5), rng)):
                if phase == BASELINE or not memory_full:
                    em.background_error(t)
                    continue
                payment_id = em.payment_id()
                em.emit(t, {
                    "service": "payment-service", "level": "ERROR", "component": "redis-cache",
                    "message": "Idempotency key write failed", "error": OOM,
                    "operation": "SET", "key": f"{self.idem_prefix}{payment_id}",
                })
                em.api_failure(t, 500, v["api_p95_latency_ms"] * rng.uniform(0.5, 1.0),
                               "payment rejected: idempotency store unavailable")
        return em.records()

    def ground_truth(self, timeline: Timeline) -> dict:
        container = lookup(self.cfg.redis, "resources.memory_limit")
        return {
            "scenario": self.name,
            "incident_type": "redis-memory-exhaustion",
            "trigger": {
                "time": iso(timeline.ramp_start),
                "event": "customer profile cache warm-up started writing profiles with no TTL",
                "evidence": "payment-service log 'Customer profile cache warm-up started' (ttl_seconds=0)",
            },
            "root_cause": {
                "service": "redis",
                "component": "memory / eviction policy",
                "summary": (
                    f"Redis hit maxmemory ({lookup(self.cfg.redis, 'redis.memory.maxmemory')}). Customer profiles "
                    f"are cached with ttl_seconds={self.profile_ttl}, and maxmemory-policy={self.policy} can only "
                    f"evict keys that have a TTL. Sessions and idempotency keys were evicted instead (hit ratio "
                    f"fell, evictions rose), and once nothing evictable was left every write failed with '{OOM}'."
                ),
                "config_refs": [
                    "configs/payment-service.yaml: cache.keyspaces.customer_profile.ttl_seconds",
                    "configs/redis.yaml: redis.memory.maxmemory",
                    "configs/redis.yaml: redis.memory.maxmemory-policy",
                ],
            },
            "contributing_factors": [
                "The daily warm-up job (cache.keyspaces.customer_profile.prewarm) bulk-loads profiles with no "
                "memory budget.",
                f"maxmemory is set well below the container memory limit ({container}).",
                "Idempotency keys share the cache instance, so a cache problem becomes a payment failure.",
            ],
            "propagation": ["redis (memory full, evictions, latency)", "payment-service (cache misses, write failures)",
                            "postgres (extra reads)", "payment-api (latency, some 5xx)"],
            "key_evidence": {
                "metrics": ["redis_memory_utilization_percent", "redis_evicted_keys_total",
                            "redis_cache_hit_ratio_percent", "redis_latency_ms", "api_p95_latency_ms"],
                "logs": [f"error:'{OOM}'", "message:'Redis cache write failed'",
                         "message:'Idempotency key write failed'"],
            },
            "red_herrings": [
                "DB pool utilization and postgres CPU rise moderately, as a consequence of cache misses.",
                "Background CardNetworkTimeout errors exist at the same low rate before the incident.",
            ],
            "expected_runbooks": ["redis-memory-exhaustion", "high-api-latency", "redis-cache-stampede"],
            "expected_remediation": [
                {"file": "configs/payment-service.yaml", "key": "cache.keyspaces.customer_profile.ttl_seconds",
                 "current": self.profile_ttl, "proposed": 3600,
                 "rationale": "Make profiles evictable under volatile-lru and bound the cache size."},
                {"file": "configs/redis.yaml", "key": "redis.memory.maxmemory",
                 "current": lookup(self.cfg.redis, "redis.memory.maxmemory"), "proposed": "1gb",
                 "rationale": f"Use more of the {container} container limit while leaving room for fork and "
                              f"fragmentation."},
                {"file": "configs/redis.yaml", "key": "redis.memory.maxmemory-policy",
                 "current": self.policy, "proposed": self.policy,
                 "rationale": "Keep volatile-lru once profiles have a TTL. allkeys-lru would also evict "
                              "idempotency keys, which must not be lost; move those to a separate noeviction "
                              "instance."},
            ],
        }
