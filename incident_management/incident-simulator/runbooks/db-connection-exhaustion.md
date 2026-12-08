# Database Connection Pool Exhaustion

| Field | Value |
|---|---|
| Runbook ID | db-connection-exhaustion |
| Severity | SEV1 |
| Services | payment-service, postgres, payment-api |
| Owner | payments-core |
| Related runbooks | thread-pool-exhaustion, postgres-slow-queries, postgres-lock-contention, high-api-latency, high-5xx-error-rate |

## Symptoms

- `db_pool_utilization_percent{service="payment-service"}` pinned at or near 100%.
- `db_active_connections{service="payment-service"}` flat at the pool ceiling (10, from `database.pool.max_connections`).
- `db_pool_pending_requests{service="payment-service"}` > 0 and rising: request threads are queued waiting for a connection.
- payment-service ERROR logs: `exception: "ConnectionPoolExhausted"`, `message: "Unable to acquire database connection"`, with `pool_size: 10` and `timeout_ms: 3000`.
- Upstream: `api_p95_latency_ms{service="payment-api"}` jumps to roughly 3000 ms (the acquire timeout) and `http_5xx_rate_percent` breaches the 0.5% SLO.
- `db_cpu_utilization_percent{service="postgres"}` is often normal or low. The bottleneck is the client pool, not the database.
- Often starts around 10:25 UTC when `jobs.settlement_batch` runs.

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Pool saturation (alert at > 90 for 2m)
max_over_time(db_pool_utilization_percent{service="payment-service"}[5m])

# Threads waiting for a connection
db_pool_pending_requests{service="payment-service"}

# Active connections vs configured ceiling
db_active_connections{service="payment-service"}

# Is the database itself the bottleneck? (low CPU means the client pool is the limit)
db_cpu_utilization_percent{service="postgres"}

# Upstream impact
api_p95_latency_ms{service="payment-api"}
http_5xx_rate_percent{service="payment-api"}

# Server-side connection count, from postgres_exporter (standard exporter)
sum by (state) (pg_stat_activity_count{datname="payments"})
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
service:"payment-service" and level:"ERROR" and exception:"ConnectionPoolExhausted"
```

Query DSL:
```json
{
  "query": {
    "bool": {
      "filter": [
        { "term": { "service": "payment-service" } },
        { "term": { "level": "ERROR" } },
        { "term": { "exception": "ConnectionPoolExhausted" } },
        { "range": { "timestamp": { "gte": "now-30m" } } }
      ]
    }
  },
  "aggs": {
    "per_minute": { "date_histogram": { "field": "timestamp", "fixed_interval": "1m" } },
    "pool_size": { "terms": { "field": "pool_size" } }
  },
  "sort": [{ "timestamp": "asc" }]
}
```

Find the first error to line up with deployments or job schedules (sort ascending, `size: 1`).

## Root Causes

Ranked from most to least likely:

1. **Pool undersized for concurrency.** `configs/payment-service.yaml: database.pool.max_connections` is 10 while `server.worker_threads` is 64, so up to 54 threads can block on the pool. Confirm: `db_active_connections` flat at 10 while `db_pool_pending_requests` > 0 and postgres CPU < 60%. Rule out: if active connections are below 10 while errors occur, look for leaks (cause 4).
2. **Settlement batch shares the request pool.** `configs/payment-service.yaml: jobs.settlement_batch.uses_request_pool: true` with `parallelism: 16`, which is more than the whole pool. Confirm: onset at about 10:25 (`schedule: "25 10 * * *"`), and `pg_stat_activity` shows `application_name`/queries from settlement holding connections. Rule out: errors outside the batch window.
3. **Slow or unbounded queries holding connections.** `configs/payment-service.yaml: database.statement_timeout_ms: 0` and `configs/postgres.yaml: postgres.timeouts.statement_timeout: 0`, so a slow query holds its connection indefinitely. Confirm: `pg_stat_activity` rows with `now() - query_start > 5s`, and postgres slow-query log entries. See postgres-slow-queries.
4. **Connection leak.** `database.pool.leak_detection_threshold_ms: 0` (disabled). Confirm: `db_active_connections` stays at max even after traffic drops, and connections in `idle in transaction` state. Rule out: active count falls when load falls.
5. **Lock waits.** Transactions block on row locks and keep connections busy. Confirm with postgres-lock-contention queries (`pg_locks` with `granted = false`).

## Remediation Steps

### Immediate mitigation

1. Pause the settlement batch if it is running: set `jobs.settlement_batch.enabled: false` and roll the deployment, or use the job's admin toggle if one is available.
2. Cancel long-running queries on postgres (only `payment_svc`, only those older than 30s):
   ```sql
   SELECT pg_cancel_backend(pid) FROM pg_stat_activity
   WHERE usename = 'payment_svc' AND state = 'active' AND now() - query_start > interval '30 seconds';
   ```
3. Raise the pool size (see the permanent fix) and roll payment-service. This is safe: postgres has `max_connections: 100`, `superuser_reserved_connections: 3`, and the client uses only 10.

### Permanent fix

Sizing: `pool size ≈ peak RPS × p95 query time (s) × 1.2 headroom`. Example: 250 RPS × 0.08 s × 1.2 ≈ 24, rounded to 30. Constraint: `sum over replicas(request pool + batch pool) + admin/exporter/replication (~10) ≤ max_connections − superuser_reserved_connections = 97`. With 1 replica, 30 + 8 = 38, which leaves room to scale to 2 replicas (76).

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
   pool:
-    max_connections: 10            # per replica
+    max_connections: 30            # per replica; 1 replica x (30 + 8 batch) = 38 <= 97 usable (room for 2 replicas)
     min_idle: 2
-    acquire_timeout_ms: 3000       # wait time before ConnectionPoolExhausted is thrown
+    acquire_timeout_ms: 1000       # fail fast instead of tying up workers
     idle_timeout_ms: 600000
     max_lifetime_ms: 1800000
-    leak_detection_threshold_ms: 0 # disabled
+    leak_detection_threshold_ms: 10000
-  statement_timeout_ms: 0          # 0 = no client-side statement timeout
+  statement_timeout_ms: 2000       # below request_timeout_ms (5000)
@@
 jobs:
   settlement_batch:
     enabled: true
     schedule: "25 10 * * *"        # daily merchant settlement run
-    parallelism: 16
-    uses_request_pool: true        # shares database.pool with online traffic
+    parallelism: 8
+    uses_request_pool: false       # dedicated pool, max 8 connections
```

Also lower `server.worker_threads` toward about 2× the pool size if thread-pool-exhaustion is observed. Move the settlement batch off peak hours.

Rollback: revert the Helm values to release 2.14.3 (`helm rollback payment-service <previous-revision>`). If postgres shows `FATAL: sorry, too many clients already` after the change, reduce `max_connections` per replica first.

## Verification

- `db_pool_utilization_percent` stays below 70% at peak and during the 10:25 batch window.
- `db_pool_pending_requests == 0` for 15 minutes.
- No new `ConnectionPoolExhausted` logs (KQL above returns 0 hits for `now-15m`).
- `api_p95_latency_ms < 300` and `http_5xx_rate_percent < 0.5`.
- `sum(pg_stat_activity_count{datname="payments"}) < 90`.
