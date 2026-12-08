# PostgreSQL Slow Queries

| Field | Value |
|---|---|
| Runbook ID | postgres-slow-queries |
| Severity | SEV2 |
| Services | postgres, payment-service |
| Owner | platform-data |
| Related runbooks | db-connection-exhaustion, postgres-lock-contention, disk-io-saturation, cpu-saturation-throttling, high-api-latency |

## Symptoms

- `db_cpu_utilization_percent{service="postgres"}` above 80% (`resources.cpu_cores: 2`).
- `db_active_connections` near the pool max, and `db_pool_pending_requests > 0`. Long queries hold connections.
- Postgres slow-query log: `duration: 2345.678 ms  statement: ...` (logged above `log_min_duration_statement: 1000`).
- `api_p95_latency_ms` rises in step with postgres CPU.

## Diagnostic Queries

### Metrics (PromQL)

```promql
db_cpu_utilization_percent{service="postgres"}
db_active_connections{service="payment-service"}
db_pool_pending_requests{service="payment-service"}

# Longest running transaction, from postgres_exporter (standard exporter)
pg_stat_activity_max_tx_duration{datname="payments"}

# Rows read via seq scan vs index, from postgres_exporter
sum(rate(pg_stat_user_tables_seq_tup_read{datname="payments"}[5m])) by (relname)
sum(rate(pg_stat_user_tables_idx_tup_fetch{datname="payments"}[5m])) by (relname)

# Temp spill (sorts above work_mem)
rate(pg_stat_database_temp_bytes{datname="payments"}[5m])
```

SQL:
```sql
-- Top statements by total time (requires pg_stat_statements)
SELECT left(query, 100), calls, round(mean_exec_time) AS mean_ms, round(total_exec_time) AS total_ms
FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 10;

-- Currently running long queries
SELECT pid, now() - query_start AS runtime, state, left(query, 120)
FROM pg_stat_activity WHERE state <> 'idle' AND now() - query_start > interval '1 second'
ORDER BY runtime DESC;
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
service:"postgres" and message:"duration:"
```

Query DSL:
```json
{
  "query": {
    "bool": {
      "filter": [
        { "term": { "service": "postgres" } },
        { "match_phrase": { "message": "duration:" } },
        { "range": { "timestamp": { "gte": "now-1h" } } }
      ]
    }
  },
  "aggs": { "per_minute": { "date_histogram": { "field": "timestamp", "fixed_interval": "1m" } } },
  "sort": [{ "timestamp": "desc" }],
  "size": 50
}
```

## Root Causes

Ranked from most to least likely:

1. **Missing index or bad plan after a data-growth/stats change.** Confirm: `EXPLAIN (ANALYZE, BUFFERS)` of the top statement shows `Seq Scan` on a large table, and `seq_tup_read` is high. Rule out: the plan uses an index and runtime is dominated by lock waits (see postgres-lock-contention).
2. **Unbounded queries with no timeout.** `configs/payment-service.yaml: database.statement_timeout_ms: 0` and `configs/postgres.yaml: postgres.timeouts.statement_timeout: 0`. A runaway query runs until finished. Confirm: `pg_stat_activity_max_tx_duration` of minutes.
3. **Settlement batch's heavy aggregate queries.** `jobs.settlement_batch` (10:25, `parallelism: 16`). Confirm: top statements come from settlement and onset at 10:25.
4. **Cache-miss load.** Low `redis_cache_hit_ratio_percent` multiplies profile lookups. Confirm: hit ratio dropped first (see redis-cache-stampede).
5. **Stale statistics or table bloat.** Confirm: `pg_stat_user_tables.last_autoanalyze` is old and `n_dead_tup` is high.
6. **Sorts spilling to disk.** `postgres.memory.work_mem: 4MB`. Confirm: temp_bytes rising and `Sort Method: external merge` in EXPLAIN.

## Remediation Steps

### Immediate mitigation

1. Cancel runaway queries: `SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE usename='payment_svc' AND now()-query_start > interval '30 seconds';`
2. Pause the settlement batch if it is the source.
3. Run `ANALYZE <table>;` if the statistics are stale (cheap and safe).
4. Add the missing index without blocking writes: `CREATE INDEX CONCURRENTLY idx_... ON ...;`

### Permanent fix

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
-  statement_timeout_ms: 0          # 0 = no client-side statement timeout
+  statement_timeout_ms: 2000       # less than request_timeout_ms (5000)
```

```diff
--- configs/postgres.yaml
+++ configs/postgres.yaml
   memory:
     shared_buffers: 1GB
     effective_cache_size: 3GB
-    work_mem: 4MB
+    work_mem: 16MB                 # 16MB x ~40 active sessions stays well within 4Gi
@@
   logging:
-    log_min_duration_statement: 1000           # log statements slower than 1s
+    log_min_duration_statement: 250
```

- Give settlement its own role with a longer timeout: `ALTER ROLE settlement_job SET statement_timeout = '60s';`
- Rollback: `ALTER SYSTEM RESET work_mem; SELECT pg_reload_conf();`. Revert the client timeout with a Helm rollback. Drop a new index with `DROP INDEX CONCURRENTLY` if it regresses writes.

## Verification

- Top statements' `mean_exec_time` below 50 ms, and no `duration:` logs above 1000 ms for 30 minutes.
- `db_cpu_utilization_percent < 60` at peak.
- `db_pool_pending_requests == 0` and `api_p95_latency_ms < 300`.
