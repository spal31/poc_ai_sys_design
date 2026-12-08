# Disk I/O Saturation

| Field | Value |
|---|---|
| Runbook ID | disk-io-saturation |
| Severity | SEV2 |
| Services | postgres, payment-service |
| Owner | platform-data |
| Related runbooks | postgres-slow-queries, postgres-replication-lag, db-connection-exhaustion |

## Symptoms

- Postgres queries slow down across the board, while `db_cpu_utilization_percent{service="postgres"}` stays moderate (CPU is waiting on I/O).
- `db_pool_utilization_percent{service="payment-service"}` climbs because queries hold connections longer.
- Node I/O utilization near 100%, and gp3 volume IOPS at the provisioned limit (`provisioned_iops: 3000`).
- Postgres logs show frequent `checkpoint starting: wal` and long `checkpoint complete` write times (`log_checkpoints: on`).
- Note: disk metrics come from standard exporters (node_exporter, postgres_exporter).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Device utilization (alert at > 0.9 for 10m)
rate(node_disk_io_time_seconds_total{instance=~"postgres.*"}[5m])

# IOPS against the 3000 provisioned
sum(rate(node_disk_reads_completed_total{instance=~"postgres.*"}[5m]) + rate(node_disk_writes_completed_total{instance=~"postgres.*"}[5m]))

# Average I/O latency
rate(node_disk_write_time_seconds_total[5m]) / rate(node_disk_writes_completed_total[5m])

# Requested checkpoints (WAL-driven) vs timed checkpoints, from postgres_exporter
rate(pg_stat_bgwriter_checkpoints_req_total[15m])
rate(pg_stat_bgwriter_checkpoints_timed_total[15m])

# Buffer cache hit ratio (below 0.99 means reads go to disk)
sum(rate(pg_stat_database_blks_hit{datname="payments"}[5m])) /
  (sum(rate(pg_stat_database_blks_hit{datname="payments"}[5m])) + sum(rate(pg_stat_database_blks_read{datname="payments"}[5m])))

# Free space
node_filesystem_avail_bytes{mountpoint="/var/lib/postgresql"} / node_filesystem_size_bytes{mountpoint="/var/lib/postgresql"}

db_pool_utilization_percent{service="payment-service"}
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
service:"postgres" and (message:"checkpoint complete" or message:"checkpoints are occurring too frequently" or message:"automatic vacuum")
```

Query DSL:
```json
{
  "query": {
    "bool": {
      "filter": [
        { "term": { "service": "postgres" } },
        { "range": { "timestamp": { "gte": "now-2h" } } }
      ],
      "should": [
        { "match_phrase": { "message": "checkpoints are occurring too frequently" } },
        { "match_phrase": { "message": "checkpoint complete" } },
        { "match_phrase": { "message": "automatic vacuum" } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": { "per_10m": { "date_histogram": { "field": "timestamp", "fixed_interval": "10m" } } }
}
```

## Root Causes

Ranked from most to least likely:

1. **Write burst forces frequent checkpoints.** The settlement batch at 10:25 generates a lot of WAL, and `configs/postgres.yaml: postgres.wal.max_wal_size: 2GB` triggers requested checkpoints. Confirm: `checkpoints_req` greater than `checkpoints_timed` and the "occurring too frequently" log. Rule out: only timed checkpoints.
2. **Working set larger than memory.** `configs/postgres.yaml: postgres.memory.shared_buffers: 1GB` on a 4Gi node. Confirm: buffer hit ratio below 0.99 and high `blks_read`.
3. **Sequential scans from missing indexes** (see postgres-slow-queries). Confirm: `pg_stat_user_tables.seq_tup_read` growing fast.
4. **Autovacuum on large tables.** `autovacuum_vacuum_scale_factor: 0.2` delays vacuum, then runs it on huge tables. Confirm: `automatic vacuum` log lines in the window.
5. **Volume IOPS/throughput cap.** `resources.storage.provisioned_iops: 3000`. Confirm: IOPS flat at about 3000.
6. **Temp files from sorts** exceeding `work_mem: 4MB`. Confirm: `pg_stat_database_temp_bytes` rising.

## Remediation Steps

### Immediate mitigation

1. Pause the settlement batch or other bulk writers.
2. If autovacuum is the I/O hog on a non-critical table, throttle it: `ALTER TABLE <t> SET (autovacuum_vacuum_cost_delay = 10);`. Do not kill anti-wraparound vacuums.
3. If free disk space is below 10%, delete old WAL only through proper tooling (check for stale replication slots, `pg_replication_slots`). Never `rm` from `pg_wal`.
4. Raise gp3 IOPS online (AWS `modify-volume`, no downtime) to 6000.

### Permanent fix

```diff
--- configs/postgres.yaml
+++ configs/postgres.yaml
   wal:
     wal_level: replica
-    max_wal_size: 2GB
-    checkpoint_timeout: 5min
+    max_wal_size: 8GB
+    checkpoint_timeout: 15min
+    checkpoint_completion_target: 0.9
@@
   autovacuum:
     enabled: true
     autovacuum_max_workers: 3
-    autovacuum_vacuum_scale_factor: 0.2
+    autovacuum_vacuum_scale_factor: 0.05
@@
   storage:
     size: 200Gi
     class: gp3
-    provisioned_iops: 3000
+    provisioned_iops: 6000
```

- Chunk the settlement writes. Add the missing indexes identified in postgres-slow-queries.
- Rollback: the WAL and autovacuum settings take effect on `pg_reload_conf()` and can be reverted with `ALTER SYSTEM RESET`. IOPS can be lowered after the 6-hour AWS modification cooldown.

## Verification

- `rate(node_disk_io_time_seconds_total[5m]) < 0.7` at peak and during the batch.
- `checkpoints_req` rate is about 0, and there are no "too frequently" logs.
- `db_pool_utilization_percent < 70` and `api_p95_latency_ms < 300`.
