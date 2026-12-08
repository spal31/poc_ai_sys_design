# PostgreSQL Lock Contention

| Field | Value |
|---|---|
| Runbook ID | postgres-lock-contention |
| Severity | SEV2 |
| Services | postgres, payment-service |
| Owner | platform-data |
| Related runbooks | db-connection-exhaustion, postgres-slow-queries, high-api-latency |

## Symptoms

- `db_active_connections{service="payment-service"}` at the pool max, but `db_cpu_utilization_percent{service="postgres"}` is low. Sessions are waiting, not working.
- `db_pool_pending_requests` rises, followed by `ConnectionPoolExhausted` errors.
- Postgres logs: `process <pid> still waiting for ShareLock on transaction ... after 1000.123 ms` (`log_lock_waits: on`, `deadlock_timeout: 1s`), and `deadlock detected`.
- Specific operations stall (for example, updates to the same merchant or ledger rows during the settlement batch at 10:25).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Sessions waiting on locks, from postgres_exporter (standard exporter)
sum(pg_locks_count{datname="payments", mode=~".*ExclusiveLock"}) by (mode)
pg_stat_activity_count{datname="payments", state="active"}
sum by (wait_event_type) (pg_stat_activity_wait_event_count{datname="payments"})   # if the custom query is enabled

# Deadlocks
rate(pg_stat_database_deadlocks{datname="payments"}[5m])

# Low CPU while the pool is full indicates waiting, not work
db_cpu_utilization_percent{service="postgres"}
db_pool_utilization_percent{service="payment-service"}
db_pool_pending_requests{service="payment-service"}
```

SQL (run on the primary):
```sql
SELECT blocked.pid AS blocked_pid, blocking.pid AS blocking_pid,
       now() - blocked.query_start AS waited, blocking.state AS blocking_state,
       blocking.application_name, left(blocking.query, 120) AS blocking_query
FROM pg_stat_activity blocked
JOIN pg_stat_activity blocking ON blocking.pid = ANY(pg_blocking_pids(blocked.pid))
ORDER BY waited DESC;
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
service:"postgres" and (message:"still waiting for" or message:"deadlock detected" or message:"canceling statement due to lock timeout")
```

Query DSL:
```json
{
  "query": {
    "bool": {
      "filter": [
        { "term": { "service": "postgres" } },
        { "range": { "timestamp": { "gte": "now-1h" } } }
      ],
      "should": [
        { "match_phrase": { "message": "still waiting for" } },
        { "match_phrase": { "message": "deadlock detected" } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": { "per_minute": { "date_histogram": { "field": "timestamp", "fixed_interval": "1m" } } }
}
```

## Root Causes

Ranked from most to least likely:

1. **Settlement batch holds row locks on hot rows.** `configs/payment-service.yaml: jobs.settlement_batch` (`parallelism: 16`, at 10:25) updates merchant and ledger rows that online payments also update. Confirm: the blocking `application_name` or query is the settlement job, and onset is around 10:25.
2. **Idle-in-transaction sessions hold locks.** `configs/postgres.yaml: postgres.timeouts.idle_in_transaction_session_timeout: 0`. Confirm: blockers have `state = 'idle in transaction'`.
3. **No lock timeout.** `configs/postgres.yaml: postgres.timeouts.lock_timeout: 0`, so waiters queue forever and hold pool connections. Confirm: `waited` greater than 5s in the query above.
4. **DDL or migration taking an ACCESS EXCLUSIVE lock.** Confirm: the blocker query is `ALTER TABLE`/`CREATE INDEX` (non-concurrent). Check the deploy history.
5. **Inconsistent lock ordering** causing deadlocks. Confirm: rising `pg_stat_database_deadlocks`.

## Remediation Steps

### Immediate mitigation

1. Identify the head blocker (query above) and cancel it, escalating to terminate only if cancel fails:
   ```sql
   SELECT pg_cancel_backend(<blocking_pid>);
   SELECT pg_terminate_backend(<blocking_pid>);   -- only if cancel did not work
   ```
2. If the blocker is the settlement batch, pause it (`jobs.settlement_batch.enabled: false`) and rerun it off-peak.
3. If the blocker is a migration, abort it and reschedule it with `CREATE INDEX CONCURRENTLY` or a `lock_timeout`.

### Permanent fix

```diff
--- configs/postgres.yaml
+++ configs/postgres.yaml
   timeouts:
-    statement_timeout: 0                       # disabled
-    lock_timeout: 0                            # disabled
-    idle_in_transaction_session_timeout: 0     # disabled
+    statement_timeout: 0                       # set per role instead (see below)
+    lock_timeout: 2s
+    idle_in_transaction_session_timeout: 60s
     deadlock_timeout: 1s
```

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
   settlement_batch:
     enabled: true
     schedule: "25 10 * * *"        # daily merchant settlement run
-    parallelism: 16
-    uses_request_pool: true        # shares database.pool with online traffic
+    parallelism: 4                 # fewer concurrent lockers on hot merchant rows
+    uses_request_pool: false
```

- Per-role statement timeout: `ALTER ROLE payment_svc SET statement_timeout = '2s';`
- Batch updates should commit in small chunks (≤ 500 rows) and lock rows in a consistent order (`ORDER BY id ... FOR UPDATE`).
- Rollback: `ALTER SYSTEM RESET lock_timeout; SELECT pg_reload_conf();` (no restart needed for these parameters).

## Verification

- The blocking-pids query returns no rows older than 1s.
- No `still waiting for` log lines for 30 minutes, and `rate(pg_stat_database_deadlocks[5m]) == 0`.
- `db_pool_pending_requests == 0` and `db_pool_utilization_percent < 70`, including during the settlement window.
