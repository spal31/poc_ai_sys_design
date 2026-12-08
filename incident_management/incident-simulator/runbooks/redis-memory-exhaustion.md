# Redis Memory Exhaustion

| Field | Value |
|---|---|
| Runbook ID | redis-memory-exhaustion |
| Severity | SEV1 |
| Services | redis, payment-service, payment-api |
| Owner | platform-data |
| Related runbooks | redis-cache-stampede, high-5xx-error-rate, high-api-latency, bad-deployment-config-drift |

## Symptoms

- `redis_memory_utilization_percent{service="redis"}` at or near 100%, and `redis_memory_used_mb` flat at about 512 (`maxmemory: 512mb`).
- `rate(redis_evicted_keys_total[5m])` spikes, then drops to about 0 even though memory stays full. This means no evictable (TTL) keys are left.
- payment-service WARN logs: `component: "redis-cache"`, `message: "Redis cache write failed"`, `error: "OOM command not allowed"`, `operation: "SET"`.
- `redis_cache_hit_ratio_percent` falls because new profiles cannot be cached and sessions are evicted, so cache-aside misses go to postgres.
- Payment creation fails: idempotency-key writes are `required: true`, so OOM on `SET idempotency:*` fails the request. `http_5xx_rate_percent{service="payment-api"}` rises.
- Users are logged out unexpectedly (session keys evicted).
- Often follows the customer-profile prewarm at 11:20 (`prewarm.schedule: "20 11 * * *"`).

## Diagnostic Queries

### Metrics (PromQL)

```promql
redis_memory_utilization_percent{service="redis"}
redis_memory_used_mb{service="redis"}

# Eviction rate: high, then about 0 while memory stays full means the volatile keyspace is drained
rate(redis_evicted_keys_total{service="redis"}[5m])
increase(redis_evicted_keys_total{service="redis"}[1h])

redis_cache_hit_ratio_percent{service="redis"}
redis_latency_ms{service="redis"}

# Knock-on effect on postgres from cache misses
db_cpu_utilization_percent{service="postgres"}
http_5xx_rate_percent{service="payment-api"}

# Keys with vs without TTL, from redis_exporter (standard exporter)
redis_db_keys{db="db0"} - redis_db_keys_expiring{db="db0"}
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
service:"payment-service" and component:"redis-cache" and error:"OOM command not allowed"
```

Query DSL (breakdown by key prefix shows whether idempotency writes are failing):
```json
{
  "query": {
    "bool": {
      "filter": [
        { "term": { "service": "payment-service" } },
        { "term": { "component": "redis-cache" } },
        { "match_phrase": { "error": "OOM command not allowed" } },
        { "range": { "timestamp": { "gte": "now-1h" } } }
      ]
    }
  },
  "aggs": {
    "per_minute": { "date_histogram": { "field": "timestamp", "fixed_interval": "1m" } },
    "by_operation": { "terms": { "field": "operation" } },
    "idempotency_failures": { "filter": { "prefix": { "key": "idempotency:" } } }
  }
}
```

On redis directly:
```
redis-cli INFO memory          # used_memory, maxmemory, maxmemory_policy
redis-cli INFO keyspace        # keys vs expires: a large gap means many non-TTL keys
redis-cli --bigkeys
redis-cli --scan --pattern 'customer:profile:*' | head -5 | xargs -n1 redis-cli TTL   # -1 = no TTL
```

## Root Causes

Ranked from most to least likely:

1. **Non-expiring customer profiles fill memory.** `configs/payment-service.yaml: cache.keyspaces.customer_profile.ttl_seconds: 0` means profile keys never expire. Combined with `configs/redis.yaml: redis.memory.maxmemory-policy: volatile-lru`, they are never evicted either. Confirm: `INFO keyspace` shows `keys` much larger than `expires`, and `TTL customer:profile:<id>` returns `-1`. Rule out: if most keys have TTLs, look at cause 3.
2. **Eviction policy only evicts TTL keys.** With `volatile-lru`, only sessions (`ttl_seconds: 1800`) and idempotency keys (`ttl_seconds: 86400`) are evicted. Once those are gone, every write returns OOM. Confirm: evictions spike, then reach about 0 while memory stays at 100%.
3. **maxmemory too low for the dataset.** `configs/redis.yaml: redis.memory.maxmemory: 512mb` against a `resources.memory_limit: 2Gi` container. Confirm: profile dataset size (`MEMORY USAGE` sample × key count) is greater than 512 MB.
4. **Prewarm job bulk-loads profiles.** `cache.keyspaces.customer_profile.prewarm` (11:20 daily, `batch_size: 5000`). Confirm: `redis_memory_used_mb` climbs steeply starting at 11:20.
5. **Large values or leaking keyspace** (an unexpected prefix). Confirm with `redis-cli --bigkeys` and `--memkeys`.

Note: the eviction of idempotency keys under memory pressure is itself a correctness risk (duplicate payment protection is lost). Check for duplicate charges after the incident.

## Remediation Steps

### Immediate mitigation

1. Raise the memory limit at runtime (fits within the 2Gi container; leave headroom for RDB fork copy-on-write and fragmentation):
   ```
   redis-cli CONFIG SET maxmemory 1200mb
   ```
2. Give existing profile keys a TTL so they become evictable:
   ```
   redis-cli --scan --pattern 'customer:profile:*' | xargs -L 500 -I{} redis-cli EXPIRE {} 3600
   ```
   Or, if profiles can be refetched, `UNLINK` a batch of them to free memory immediately.
3. Disable the profile prewarm until the fix is deployed (`prewarm.enabled: false`).
4. Do not switch to `allkeys-lru` as a quick fix: it would evict idempotency keys too, with no TTL priority.

### Permanent fix

Sizing: `maxmemory ≈ (profiles × avg size) + (sessions × avg size) + (idempotency keys/day × avg size)`, × 1.3 headroom, kept at ≤ 60% of the container limit (2Gi) to leave room for fork COW.

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
     customer_profile:
       key_prefix: "customer:profile:"
-      ttl_seconds: 0               # 0 = no expiry
+      ttl_seconds: 3600            # every cache key must expire under volatile-lru
       prewarm:
         enabled: true
         schedule: "20 11 * * *"    # daily warm-up of active customer profiles
-        batch_size: 5000
+        batch_size: 1000
```

```diff
--- configs/redis.yaml
+++ configs/redis.yaml
   memory:
-    maxmemory: 512mb
+    maxmemory: 1200mb                  # ~60% of 2Gi container limit
     maxmemory-policy: volatile-lru     # only keys WITH a TTL are eligible for eviction
     maxmemory-samples: 5
-    lazyfree-lazy-eviction: "no"
+    lazyfree-lazy-eviction: "yes"
```

Longer term, move idempotency keys to a separate Redis instance with `maxmemory-policy: noeviction`, so cache pressure can never evict them. Add an alert on `redis_memory_utilization_percent > 85`.

Rollback: `CONFIG SET maxmemory 512mb` reverts the runtime change. Revert the TTL change with a Helm rollback of payment-service. Existing TTLs simply expire, which is harmless.

## Verification

- `redis_memory_utilization_percent < 80` and stable through the 11:20 prewarm window.
- `rate(redis_evicted_keys_total[5m])` low and steady, not zero while memory is at 100%.
- `INFO keyspace`: `expires` is about equal to `keys`.
- No `OOM command not allowed` logs for 30 minutes.
- `redis_cache_hit_ratio_percent` back above 90%, and `http_5xx_rate_percent < 0.5`.
