# PostgreSQL Replication Lag

| Field | Value |
|---|---|
| Runbook ID | postgres-replication-lag |
| Severity | SEV3 |
| Services | postgres |
| Owner | platform-data |
| Related runbooks | disk-io-saturation, postgres-slow-queries, postgres-lock-contention |

## Symptoms

- The async reporting replica `postgres-replica-0` falls behind the primary (seconds to minutes).
- Reporting dashboards and settlement reconciliation reports show stale data.
- WAL piles up on the primary if a replication slot is used. Disk usage grows in `pg_wal`.
- The online payment path is not affected directly (`mode: async`, `synchronous_commit: on` is local only). It becomes SEV2 if primary disk fills or a failover is needed.
- Note: metrics come from standard exporters (postgres_exporter on port 9187, node_exporter).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Replay lag in seconds, measured on the replica
pg_replication_lag_seconds{instance=~"postgres-replica-0.*"}

# Bytes behind, measured on the primary (alert at > 1GiB)
pg_stat_replication_pg_wal_lsn_diff{application_name="postgres-replica-0"}

# WAL retained by slots
pg_replication_slots_pg_wal_lsn_diff

# WAL generation rate on the primary (write burst?)
rate(pg_stat_wal_wal_bytes[5m])   # pg_stat_wal collector (PG14+)

# Replica I/O
rate(node_disk_io_time_seconds_total{instance=~"postgres-replica-0.*"}[5m])

db_cpu_utilization_percent{service="postgres"}
```

SQL (on the primary):
```sql
SELECT application_name, state, sent_lsn, replay_lsn,
       pg_size_pretty(pg_wal_lsn_diff(sent_lsn, replay_lsn)) AS replay_gap,
       write_lag, flush_lag, replay_lag
FROM pg_stat_replication;
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
service:"postgres" and (message:"canceling statement due to conflict with recovery" or message:"terminating walreceiver" or message:"requested WAL segment" )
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
        { "match_phrase": { "message": "conflict with recovery" } },
        { "match_phrase": { "message": "terminating walreceiver" } },
        { "match_phrase": { "message": "has already been removed" } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": { "per_10m": { "date_histogram": { "field": "timestamp", "fixed_interval": "10m" } } }
}
```

## Root Causes

Ranked from most to least likely:

1. **Write burst on the primary.** The settlement batch (`configs/payment-service.yaml: jobs.settlement_batch`, 10:25) or a bulk migration generates WAL faster than the replica replays it. Confirm: the lag starts at the batch window and recovers after it.
2. **Long-running reporting queries on the replica** delay replay (with `hot_standby_feedback` or `max_standby_streaming_delay`). Confirm: long `pg_stat_activity` queries on the replica and `conflict with recovery` logs.
3. **Replica I/O or CPU saturated.** Confirm: replica disk utilization above 90% (see disk-io-saturation).
4. **Network throughput between the AZs.** Confirm: `write_lag` (network) is large while `replay_lag − flush_lag` is small.
5. **Replica disconnected / WAL removed.** Confirm: `state` is not `streaming`, or a `requested WAL segment ... has already been removed` log. This needs a rebuild.

## Remediation Steps

### Immediate mitigation

1. Tell reporting consumers that data is stale. No action is needed on the online path.
2. Cancel long reporting queries on the replica: `SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE now()-query_start > interval '5 minutes';`
3. Pause or throttle the settlement batch if it is the WAL source.
4. If the primary's free disk drops below 15% because a slot retains WAL and the replica is unrecoverable, drop the slot (`SELECT pg_drop_replication_slot('<slot>');`) and plan a replica rebuild.
5. If the replica is broken, rebuild it with `pg_basebackup` from the primary.

### Permanent fix

```diff
--- configs/postgres.yaml
+++ configs/postgres.yaml
   wal:
     wal_level: replica
     max_wal_size: 2GB
     checkpoint_timeout: 5min
     synchronous_commit: "on"
+    wal_compression: "on"                    # less WAL volume over the network
+    max_slot_wal_keep_size: 20GB             # cap WAL retained for a lagging slot (200Gi disk)
@@
 replication:
   replicas:
     - name: postgres-replica-0
       mode: async
       purpose: reporting
+      max_standby_streaming_delay: 30s
```

- Chunk the settlement writes (commit every 500 rows) to smooth WAL generation.
- Alert at `pg_replication_lag_seconds > 300` (SEV3) and on slot retention above 10 GiB.
- Rollback: `ALTER SYSTEM RESET wal_compression; SELECT pg_reload_conf();`. Remove `max_slot_wal_keep_size` the same way.

## Verification

- `pg_replication_lag_seconds < 30` sustained, and `state = streaming` in `pg_stat_replication`.
- Primary `pg_wal` size stable, and free disk above 30%.
- The next settlement run causes lag below 120 s that recovers within 10 minutes.
