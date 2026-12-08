# High API Latency

| Field | Value |
|---|---|
| Runbook ID | high-api-latency |
| Severity | SEV2 |
| Services | payment-api, payment-service, postgres, redis |
| Owner | payments-edge |
| Related runbooks | db-connection-exhaustion, thread-pool-exhaustion, postgres-slow-queries, redis-memory-exhaustion, redis-cache-stampede, jvm-gc-pauses, cpu-saturation-throttling |

## Symptoms

- `api_p95_latency_ms{service="payment-api"}` above the 300 ms SLO for 5+ minutes.
- Clients see timeouts. payment-api's downstream timeout to payment-service is 5000 ms with 2 retries.
- May come with a rising `http_5xx_rate_percent` (see high-5xx-error-rate).
- This is an entry-point runbook: latency is a symptom. Use the triage table below to find the downstream cause.

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Edge latency and load
api_p95_latency_ms{service="payment-api"}
api_requests_per_second{service="payment-api"}

# Is it load-driven? Compare with the same time last week
api_requests_per_second{service="payment-api"} / api_requests_per_second{service="payment-api"} offset 1w

# Triage: which dependency is saturated?
db_pool_utilization_percent{service="payment-service"}
db_pool_pending_requests{service="payment-service"}
db_cpu_utilization_percent{service="postgres"}
redis_latency_ms{service="redis"}
redis_cache_hit_ratio_percent{service="redis"}
redis_memory_utilization_percent{service="redis"}

# JVM pause share, from micrometer (standard exporter)
rate(jvm_gc_pause_seconds_sum{application="payment-service"}[5m])
```

Triage table (first match wins):

| Signal | Likely cause | Go to |
|---|---|---|
| p95 ≈ 3000 ms and `db_pool_pending_requests > 0` | pool exhausted (acquire_timeout_ms 3000) | db-connection-exhaustion |
| `db_cpu_utilization_percent > 80` | expensive queries | postgres-slow-queries |
| `redis_cache_hit_ratio_percent` dropped and postgres CPU up | cache misses | redis-cache-stampede, redis-memory-exhaustion |
| `redis_latency_ms > 10` | slow redis | redis-memory-exhaustion |
| GC pause share > 10% | JVM | jvm-gc-pauses |
| RPS 2× baseline | load/retries | retry-storm-cascading-failure |
| Started right after a deploy | regression | bad-deployment-config-drift |

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL (timeouts and errors in the latency window):
```
service:("payment-service" or "payment-api") and level:("ERROR" or "WARN") and (message:*timeout* or exception:*)
```

Query DSL (top exceptions/components during the window):
```json
{
  "size": 0,
  "query": {
    "bool": {
      "filter": [
        { "terms": { "service": ["payment-api", "payment-service"] } },
        { "terms": { "level": ["ERROR", "WARN"] } },
        { "range": { "timestamp": { "gte": "now-30m" } } }
      ]
    }
  },
  "aggs": {
    "by_exception": { "terms": { "field": "exception", "size": 10 } },
    "by_component": { "terms": { "field": "component", "size": 10 } },
    "by_error": { "terms": { "field": "error", "size": 10 } }
  }
}
```

## Root Causes

Ranked from most to least likely:

1. **DB connection pool wait.** `configs/payment-service.yaml: database.pool.max_connections: 10` and `acquire_timeout_ms: 3000`. Confirm: p95 clusters near 3000 ms and `db_pool_utilization_percent ≈ 100`. Rule out: pending requests = 0.
2. **Slow postgres queries.** No statement timeout (`database.statement_timeout_ms: 0`). Confirm: `db_cpu_utilization_percent` high, and slow-query logs (`log_min_duration_statement: 1000`).
3. **Cache degradation.** Redis OOM or low hit ratio sends extra reads to postgres. Confirm: `redis_cache_hit_ratio_percent` drops at the same time as latency rises.
4. **JVM GC pauses / CPU throttling** in payment-service. Confirm with GC and cAdvisor throttling metrics.
5. **Traffic surge or retry amplification.** Confirm: RPS well above baseline, and the downstream call count is greater than the edge request count.

## Remediation Steps

### Immediate mitigation

1. Identify the saturated dependency using the triage table and run that runbook's immediate mitigation.
2. If the cause is load-driven, enable rate limiting at the load balancer for non-critical routes (`GET /v1/payments/{id}`) to protect `POST /v1/payments`.
3. If a deploy happened in the last 2 hours, roll back first (see bad-deployment-config-drift).

### Permanent fix

- Apply the cause-specific config fix from the linked runbook. The most common one is the pool sizing fix:

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
-    max_connections: 10            # per replica
+    max_connections: 30            # per replica
-    acquire_timeout_ms: 3000       # wait time before ConnectionPoolExhausted is thrown
+    acquire_timeout_ms: 1000
-  statement_timeout_ms: 0          # 0 = no client-side statement timeout
+  statement_timeout_ms: 2000
```

- Keep the timeout budget consistent: edge timeout (5000) > service `request_timeout_ms` (5000 today; reduce it to 4000) > statement timeout (2000) + acquire timeout (1000).
- Add SLO burn-rate alerts on `api_p95_latency_ms > 300`.

Rollback: Helm rollback of payment-service to the previous revision. Rate-limit rules can be removed at the load balancer.

## Verification

- `api_p95_latency_ms{service="payment-api"} < 300` for 30 minutes.
- The dependency signal from the triage table is back to baseline.
- `http_5xx_rate_percent < 0.5`.
