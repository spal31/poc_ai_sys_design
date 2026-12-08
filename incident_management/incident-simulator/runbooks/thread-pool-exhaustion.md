# Thread Pool Exhaustion

| Field | Value |
|---|---|
| Runbook ID | thread-pool-exhaustion |
| Severity | SEV1 |
| Services | payment-service, payment-api |
| Owner | payments-core |
| Related runbooks | db-connection-exhaustion, retry-storm-cascading-failure, jvm-gc-pauses, high-api-latency |

## Symptoms

- All 64 payment-service worker threads (`server.worker_threads: 64`) are busy, and new gRPC calls queue up or are rejected with `RESOURCE_EXHAUSTED` / `UNAVAILABLE`.
- `api_p95_latency_ms{service="payment-api"}` near the 5000 ms downstream timeout, and `http_5xx_rate_percent` rising.
- Usually caused by a slow dependency. Threads block in `HikariPool.getConnection` (up to `acquire_timeout_ms: 3000`), so `db_pool_pending_requests` is high, often up to 54 (64 threads − 10 connections).
- Thread dump shows most workers in `TIMED_WAITING` on the pool or in socket reads.
- Note: executor and thread metrics come from Micrometer (standard exporter).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Worker pool saturation (Micrometer executor metrics)
executor_active_threads{application="payment-service", name="grpc-worker"}
  / executor_pool_max_threads{application="payment-service", name="grpc-worker"}
executor_queued_tasks{application="payment-service", name="grpc-worker"}

# Blocked/waiting threads
jvm_threads_states_threads{application="payment-service", state=~"blocked|timed-waiting|waiting"}

# Root dependency: threads waiting on the DB pool
db_pool_pending_requests{service="payment-service"}
db_pool_utilization_percent{service="payment-service"}
redis_latency_ms{service="redis"}

api_p95_latency_ms{service="payment-api"}
http_5xx_rate_percent{service="payment-api"}
```

Thread dump: `jcmd <pid> Thread.print | grep -A3 'grpc-worker' | grep -c 'getConnection'`

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
service:"payment-service" and (exception:("ConnectionPoolExhausted" or "RejectedExecutionException") or message:"RESOURCE_EXHAUSTED")
```

Query DSL:
```json
{
  "size": 0,
  "query": {
    "bool": {
      "filter": [
        { "term": { "service": "payment-service" } },
        { "range": { "timestamp": { "gte": "now-30m" } } }
      ],
      "should": [
        { "terms": { "exception": ["ConnectionPoolExhausted", "RejectedExecutionException"] } },
        { "match_phrase": { "message": "RESOURCE_EXHAUSTED" } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": {
    "by_exception": { "terms": { "field": "exception" } },
    "per_minute": { "date_histogram": { "field": "timestamp", "fixed_interval": "1m" } }
  }
}
```

## Root Causes

Ranked from most to least likely:

1. **Threads blocked on an undersized DB pool.** `configs/payment-service.yaml: server.worker_threads: 64` against `database.pool.max_connections: 10`, with `acquire_timeout_ms: 3000`. Confirm: most threads in the dump are in `getConnection`, and `db_pool_pending_requests` is about `worker_threads − max_connections`. See db-connection-exhaustion.
2. **No statement timeout**, so threads wait on slow queries indefinitely. `database.statement_timeout_ms: 0`. Confirm: threads stuck in `SocketInputStream.read` under the JDBC driver.
3. **Retry amplification from payment-api** (`retries: 2`, timeout 5000 ms) multiplies concurrent calls. Confirm: payment-service inbound RPS is up to 3× the edge RPS (see retry-storm-cascading-failure).
4. **Slow redis** with `cache.redis.command_timeout_ms: 250` and no circuit breaker (`resilience.redis.circuit_breaker.enabled: false`). Confirm: `redis_latency_ms` elevated and threads in lettuce futures.
5. **GC pauses** stall all threads. Confirm with jvm-gc-pauses.

## Remediation Steps

### Immediate mitigation

1. Fix the blocking dependency first. Usually that means following db-connection-exhaustion (pause the settlement batch, cancel slow queries).
2. Reduce inbound concurrency: lower payment-api retries to 0 temporarily, and rate-limit at the edge.
3. Restart payment-service only if threads are deadlocked (thread dump shows `BLOCKED` cycles). Otherwise it recovers when the dependency recovers.

### Permanent fix

Size the workers to the dependency: `worker_threads ≈ pool size × 1.5–2`. Fail fast instead of queueing.

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
 server:
-  worker_threads: 64               # concurrent request handlers
-  max_concurrent_requests: 200
+  worker_threads: 48               # ~ 1.6 x pool (30)
+  max_concurrent_requests: 100     # shed load early with RESOURCE_EXHAUSTED
   request_timeout_ms: 5000
@@
   pool:
-    max_connections: 10            # per replica
+    max_connections: 30            # per replica; total within 97 usable postgres connections
     min_idle: 2
-    acquire_timeout_ms: 3000       # wait time before ConnectionPoolExhausted is thrown
+    acquire_timeout_ms: 1000
@@
-  statement_timeout_ms: 0          # 0 = no client-side statement timeout
+  statement_timeout_ms: 2000
@@
   redis:
     retries: 1
     circuit_breaker:
-      enabled: false
+      enabled: true
```

- Rollback: Helm rollback of payment-service. If shedding (`max_concurrent_requests: 100`) rejects legitimate peak traffic, raise it to 150.

## Verification

- Worker active/max ratio below 0.7 at peak, and `executor_queued_tasks` about 0.
- `db_pool_pending_requests == 0`, with no `RESOURCE_EXHAUSTED` / `ConnectionPoolExhausted` logs for 30 minutes.
- `api_p95_latency_ms < 300` and `http_5xx_rate_percent < 0.5`.
