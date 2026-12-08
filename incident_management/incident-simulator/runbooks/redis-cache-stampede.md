# Redis Cache Stampede

| Field | Value |
|---|---|
| Runbook ID | redis-cache-stampede |
| Severity | SEV2 |
| Services | redis, payment-service, postgres |
| Owner | platform-data |
| Related runbooks | redis-memory-exhaustion, postgres-slow-queries, db-connection-exhaustion, high-api-latency |

## Symptoms

- Sharp drop in `redis_cache_hit_ratio_percent{service="redis"}` (for example, from above 95% to below 60%) within a few minutes.
- At the same time, `db_cpu_utilization_percent{service="postgres"}` and `db_pool_utilization_percent{service="payment-service"}` rise. Each customer-profile miss adds one postgres read (critical path `customer-profile-lookup`).
- `api_p95_latency_ms` rises, and may cascade into db-connection-exhaustion.
- Typical triggers: a redis restart or flush (empty cache, `appendonly: no`), mass eviction, or many keys expiring at the same moment.

## Diagnostic Queries

### Metrics (PromQL)

```promql
redis_cache_hit_ratio_percent{service="redis"}
delta(redis_cache_hit_ratio_percent{service="redis"}[10m]) < -20

# Mass eviction as the trigger
rate(redis_evicted_keys_total{service="redis"}[5m])

# Restart as the trigger, from redis_exporter (standard exporter)
redis_uptime_in_seconds < 900
redis_db_keys{db="db0"}

# Expired-keys burst (synchronized TTLs), from redis_exporter
rate(redis_expired_keys_total[1m])

# Load moved to postgres
db_cpu_utilization_percent{service="postgres"}
db_pool_utilization_percent{service="payment-service"}
db_pool_pending_requests{service="payment-service"}
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL (redis restarts and cache-related warnings):
```
(service:"redis" and message:("Server initialized" or "Ready to accept connections")) or (service:"payment-service" and component:"redis-cache")
```

Query DSL:
```json
{
  "query": {
    "bool": {
      "filter": [ { "range": { "timestamp": { "gte": "now-1h" } } } ],
      "should": [
        { "bool": { "filter": [ { "term": { "service": "redis" } }, { "match_phrase": { "message": "Ready to accept connections" } } ] } },
        { "bool": { "filter": [ { "term": { "service": "payment-service" } }, { "term": { "component": "redis-cache" } } ] } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": {
    "per_minute": { "date_histogram": { "field": "timestamp", "fixed_interval": "1m" } },
    "by_service": { "terms": { "field": "service" } }
  }
}
```

## Root Causes

Ranked from most to least likely:

1. **Cold cache after a redis restart or OOM-kill.** `configs/redis.yaml: redis.persistence.appendonly: "no"`, and the RDB snapshot (`save: "900 1 300 10"`) may be stale or missing. Confirm: `redis_uptime_in_seconds` reset and `redis_db_keys` near 0. Rule out: uptime greater than the incident duration.
2. **Mass eviction from memory pressure** (see redis-memory-exhaustion): sessions and other TTL keys are evicted. Confirm: `rate(redis_evicted_keys_total[5m])` spike just before the hit-ratio drop.
3. **Synchronized expiry.** A TTL change (for example, setting `cache.keyspaces.customer_profile.ttl_seconds` to a fixed value after a prewarm at 11:20) makes the prewarmed keys expire together at 11:20 + TTL. Confirm: `redis_expired_keys_total` burst at a predictable time.
4. **Cache write failures** (`write_failure_policy: log_and_continue`) mean misses are never repopulated. Confirm: `Redis cache write failed` logs.
5. **Key-prefix or serialization change in a deploy** invalidates all keys. Confirm: a deploy just before the drop, and a new key prefix in `SCAN` output.

## Remediation Steps

### Immediate mitigation

1. Protect postgres: if `db_pool_pending_requests > 0`, follow db-connection-exhaustion (pause the settlement batch, cancel long queries).
2. Warm the cache in a controlled way: run the profile prewarm manually with a small batch (`batch_size: 500`), not the default 5000, to avoid a burst of postgres reads.
3. If the cause is OOM write failures, fix memory first (redis-memory-exhaustion), otherwise the cache can never refill.
4. Temporarily rate-limit non-critical read paths at payment-api.

### Permanent fix

- Add TTL jitter and request coalescing (single-flight per key) in payment-service's cache-aside loader.
- Use a moderate TTL with jitter on profiles, and smaller prewarm batches:

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
     customer_profile:
       key_prefix: "customer:profile:"
-      ttl_seconds: 0               # 0 = no expiry
+      ttl_seconds: 3600            # apply +/-10% jitter in the loader
       prewarm:
         enabled: true
         schedule: "20 11 * * *"    # daily warm-up of active customer profiles
-        batch_size: 5000
+        batch_size: 1000
```

- Enable persistence so restarts are warm:

```diff
--- configs/redis.yaml
+++ configs/redis.yaml
   persistence:
-    appendonly: "no"
+    appendonly: "yes"
     save: "900 1 300 10"
```

- Size the postgres pool to survive a full cold cache. Assume a 0% hit ratio: extra DB RPS = profile lookups/s, and pool size ≈ (base + extra RPS) × p95 query time. Stay within 97 usable connections.
- Rollback: revert the Helm values. `CONFIG SET appendonly no` disables AOF at runtime.

## Verification

- `redis_cache_hit_ratio_percent > 90` within 30 minutes of warm-up.
- `db_cpu_utilization_percent` back to baseline, and `db_pool_pending_requests == 0`.
- No `redis_expired_keys_total` bursts at fixed times over the next 24 hours.
