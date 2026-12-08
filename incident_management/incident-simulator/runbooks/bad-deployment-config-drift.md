# Bad Deployment and Configuration Drift

| Field | Value |
|---|---|
| Runbook ID | bad-deployment-config-drift |
| Severity | SEV2 |
| Services | payment-api, payment-service, postgres, redis |
| Owner | payments-core |
| Related runbooks | high-5xx-error-rate, high-api-latency, db-connection-exhaustion, redis-memory-exhaustion, memory-leak-oom-kill |

## Symptoms

- A step change in `http_5xx_rate_percent`, `api_p95_latency_ms`, or `db_pool_utilization_percent` within about 15 minutes of a rollout, Helm upgrade, or runtime config change.
- New error signatures that did not exist before the change (new `exception` values, new key prefixes).
- Config drift: the running config differs from git. Examples: a `CONFIG SET` on redis or `ALTER SYSTEM` on postgres that was never committed, or a Helm value overridden by `--set`.
- Only pods on the new ReplicaSet are affected (during canary or partial rollout).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Rollout events, from kube-state-metrics (standard exporter)
changes(kube_deployment_status_observed_generation{namespace="payments"}[1h])
kube_deployment_status_replicas_updated{namespace="payments"}

# Errors per version (requires version label from build info)
sum by (version) (rate(grpc_server_handled_total{grpc_code!="OK"}[5m]))

# Compare before/after the deploy
http_5xx_rate_percent{service="payment-api"}
api_p95_latency_ms{service="payment-api"}
db_pool_utilization_percent{service="payment-service"}
db_active_connections{service="payment-service"}
redis_memory_utilization_percent{service="redis"}
redis_cache_hit_ratio_percent{service="redis"}
```

Drift checks:
```
helm get values payment-service -n payments --revision <N>   # compare with N-1
helm diff revision payment-service <N-1> <N> -n payments
redis-cli CONFIG GET maxmemory*                               # vs configs/redis.yaml
psql -c "SELECT name, setting, source FROM pg_settings WHERE source NOT IN ('default','override');"  # vs configs/postgres.yaml
psql -c "SELECT * FROM pg_file_settings WHERE applied = false;"
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL (errors after the rollout time T):
```
level:"ERROR" and service:("payment-service" or "payment-api") and not exception:"ConnectionPoolExhausted"
```

Query DSL (new error signatures: compare the windows before and after the deploy):
```json
{
  "size": 0,
  "query": {
    "bool": {
      "filter": [
        { "term": { "level": "ERROR" } },
        { "range": { "timestamp": { "gte": "now-2h" } } }
      ]
    }
  },
  "aggs": {
    "windows": {
      "date_range": {
        "field": "timestamp",
        "ranges": [ { "key": "before", "from": "now-2h", "to": "now-1h" }, { "key": "after", "from": "now-1h" } ]
      },
      "aggs": { "by_exception": { "terms": { "field": "exception", "size": 15 } } }
    }
  }
}
```

Replace the `now-1h` split with the actual rollout timestamp.

## Root Causes

Ranked from most to least likely:

1. **Config value change in the release** (Helm values for release 2.14.3 in `configs/payment-service.yaml`). High-risk keys are `database.pool.max_connections`, `database.pool.acquire_timeout_ms`, `server.worker_threads`, `database.statement_timeout_ms`, `cache.keyspaces.*.ttl_seconds`, `jobs.settlement_batch.uses_request_pool`, and `resilience.*`. Confirm: `helm diff` shows changes to these keys and the onset matches the rollout.
2. **Code regression** (new query, N+1, leak). Confirm: the errors appear only on new-version pods, with no config diff.
3. **Runtime drift on data stores** (an undocumented `CONFIG SET maxmemory` or `ALTER SYSTEM`). Confirm: running values differ from `configs/redis.yaml` / `configs/postgres.yaml`.
4. **Schema migration** taking locks or dropping an index. Confirm: migration logs and `pg_stat_user_indexes` (see postgres-lock-contention).
5. **Dependency or base-image change.** Confirm: image digest diff and changed library versions.

## Remediation Steps

### Immediate mitigation

1. Roll back first, debug second: `helm rollback payment-service <N-1> -n payments` (or `kubectl rollout undo deploy/payment-service`).
2. For data-store drift: reset to the committed value, for example `redis-cli CONFIG SET maxmemory 512mb`, or `ALTER SYSTEM RESET <param>; SELECT pg_reload_conf();`. First check that the committed value is not itself the cause. The committed configs here contain known under-sizings (pool 10, maxmemory 512mb, profile TTL 0).
3. Freeze further deploys until the incident is resolved.

### Permanent fix

- Make git the single source of truth. Persist every emergency runtime change as a commit within 24 hours, for example:

```diff
--- configs/redis.yaml
+++ configs/redis.yaml
   memory:
-    maxmemory: 512mb
+    maxmemory: 1200mb                  # persisted from incident runtime CONFIG SET
```

- Add CI validation for risky combinations: `worker_threads > 3 × pool.max_connections`, any `ttl_seconds: 0` under `maxmemory-policy: volatile-*`, `statement_timeout_ms: 0`, and `replicas × pool > postgres max_connections − superuser_reserved_connections − 10`.
- Canary 10% for 15 minutes with automated rollback on the SLO metrics (`http_5xx_rate_percent > 0.5`, `api_p95_latency_ms > 300`).
- Rollback note: a Helm rollback restores values and image together. Rolling back a schema migration needs its down-migration, so verify that it exists before deploying.

## Verification

- The metrics return to their pre-deploy baseline within 15 minutes of the rollback.
- The "after" window shows no new exception signatures.
- `helm diff` / `CONFIG GET` / `pg_settings` match git.
