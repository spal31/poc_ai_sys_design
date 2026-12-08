# Retry Storm and Cascading Failure

| Field | Value |
|---|---|
| Runbook ID | retry-storm-cascading-failure |
| Severity | SEV1 |
| Services | payment-api, payment-service, postgres, redis |
| Owner | payments-edge |
| Related runbooks | db-connection-exhaustion, thread-pool-exhaustion, high-5xx-error-rate, high-api-latency |

## Symptoms

- `api_requests_per_second{service="payment-api"}` stays normal (or clients retry too), but payment-service receives up to 3× the calls: payment-api has `retries: 2` toward payment-service with `timeout_ms: 5000`.
- After an initial dependency slowdown, load keeps rising even after the trigger is gone (a metastable failure).
- `db_pool_pending_requests` and `db_pool_utilization_percent` saturated, `http_5xx_rate_percent` high, `api_p95_latency_ms` near 5000–15000 ms (timeout × attempts).
- Logs show the same request IDs repeated, and `DEADLINE_EXCEEDED` / `UNAVAILABLE` from gRPC.

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Edge load vs baseline
api_requests_per_second{service="payment-api"}
api_requests_per_second{service="payment-api"} / api_requests_per_second{service="payment-api"} offset 1d

# Amplification factor: inbound gRPC at payment-service / edge RPS (grpc server metrics, standard exporter)
sum(rate(grpc_server_handled_total{grpc_service=~".*PaymentService"}[5m]))
  / sum(api_requests_per_second{service="payment-api"})

# Downstream saturation
db_pool_utilization_percent{service="payment-service"}
db_pool_pending_requests{service="payment-service"}
db_cpu_utilization_percent{service="postgres"}
redis_latency_ms{service="redis"}

http_5xx_rate_percent{service="payment-api"}
api_p95_latency_ms{service="payment-api"}
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
service:"payment-api" and (message:"retrying" or error:("DEADLINE_EXCEEDED" or "UNAVAILABLE"))
```

Query DSL (retry volume per minute vs downstream exhaustion errors):
```json
{
  "size": 0,
  "query": {
    "bool": {
      "filter": [ { "range": { "timestamp": { "gte": "now-30m" } } } ],
      "should": [
        { "bool": { "filter": [ { "term": { "service": "payment-api" } }, { "match_phrase": { "message": "retrying" } } ] } },
        { "bool": { "filter": [ { "term": { "service": "payment-service" } }, { "term": { "exception": "ConnectionPoolExhausted" } } ] } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": {
    "per_minute": {
      "date_histogram": { "field": "timestamp", "fixed_interval": "1m" },
      "aggs": { "by_service": { "terms": { "field": "service" } } }
    }
  }
}
```

## Root Causes

Ranked from most to least likely:

1. **Edge retries on top of a saturated, non-shedding service.** payment-api `downstream.retries: 2` (topology), combined with payment-service queueing up to 200 requests (`configs/payment-service.yaml: server.max_concurrent_requests: 200`) behind a 10-connection pool (`database.pool.max_connections: 10`). Confirm: amplification factor above 1.5 while `db_pool_pending_requests > 0`.
2. **Misaligned timeouts.** The edge timeout (5000 ms) equals `server.request_timeout_ms: 5000`, so payment-service keeps working on requests the edge has already abandoned and retried. Confirm: payment-service completes requests that take more than 5 s (wasted work).
3. **Client-side retries** (merchant SDKs) with no backoff. Confirm: edge RPS rises above baseline, with repeated idempotency keys.
4. **Redis retry without a circuit breaker.** `resilience.redis.retries: 1`, `circuit_breaker.enabled: false`. Confirm: `redis_latency_ms` high, and doubled redis ops.
5. **Initial trigger** (settlement batch at 10:25, cache stampede, deploy). Identify it using the linked runbooks. The storm continues after the trigger ends.

## Remediation Steps

### Immediate mitigation

1. Break the loop: set payment-api retries to 0 (feature flag or config) and roll payment-api.
2. Shed load at the edge: rate-limit to about 80% of the known-good capacity. Return 429 with `Retry-After`.
3. Remove the trigger: pause the settlement batch and cancel long queries (db-connection-exhaustion).
4. Once the queues drain (`db_pool_pending_requests == 0`), restore the limits gradually.

### Permanent fix

- payment-api: retries 1, with exponential backoff and jitter, a retry budget (at most 10% of requests), and retries only on `UNAVAILABLE`, never on `DEADLINE_EXCEEDED`.
- Propagate gRPC deadlines, and make payment-service's timeout lower than the edge's:

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
 server:
-  worker_threads: 64               # concurrent request handlers
-  max_concurrent_requests: 200
-  request_timeout_ms: 5000
+  worker_threads: 48
+  max_concurrent_requests: 100     # reject early (RESOURCE_EXHAUSTED) instead of queueing
+  request_timeout_ms: 4000         # < payment-api downstream timeout_ms (5000)
@@
-    max_connections: 10            # per replica
+    max_connections: 30            # per replica, within 97 usable postgres connections
@@
   redis:
     retries: 1
     circuit_breaker:
-      enabled: false
+      enabled: true
```

- Rollback: Helm rollback of either service. Rate limits can be removed at the load balancer.

## Verification

- Amplification factor (payment-service inbound / edge RPS) at or below 1.1.
- `db_pool_pending_requests == 0`, `http_5xx_rate_percent < 0.5`, and `api_p95_latency_ms < 300` for 30 minutes.
- Retry log volume back to baseline.
