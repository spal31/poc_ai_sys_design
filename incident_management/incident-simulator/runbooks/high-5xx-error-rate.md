# High 5xx Error Rate

| Field | Value |
|---|---|
| Runbook ID | high-5xx-error-rate |
| Severity | SEV1 |
| Services | payment-api, payment-service, postgres, redis |
| Owner | payments-edge |
| Related runbooks | db-connection-exhaustion, redis-memory-exhaustion, retry-storm-cascading-failure, bad-deployment-config-drift, tls-certificate-expiry, dns-resolution-network-partition, memory-leak-oom-kill |

## Symptoms

- `http_5xx_rate_percent{service="payment-api"}` above the 0.5% SLO (99.95% availability) for 5+ minutes.
- Payment creation (`POST /v1/payments`) fails, which means direct revenue impact.
- This is an entry-point runbook. 5xx at the edge almost always comes from a downstream failure on the `create-payment` path (payment-api → payment-service → redis → postgres).

## Diagnostic Queries

### Metrics (PromQL)

```promql
http_5xx_rate_percent{service="payment-api"}
api_requests_per_second{service="payment-api"}
api_p95_latency_ms{service="payment-api"}

# Triage: which dependency fails?
db_pool_utilization_percent{service="payment-service"}
db_pool_pending_requests{service="payment-service"}
redis_memory_utilization_percent{service="redis"}
rate(redis_evicted_keys_total{service="redis"}[5m])

# Pod restarts / readiness, from kube-state-metrics (standard exporter)
increase(kube_pod_container_status_restarts_total{namespace="payments"}[15m])
kube_deployment_status_replicas_unavailable{namespace="payments"}
```

Triage table:

| Dominant error in logs | Go to |
|---|---|
| `exception: "ConnectionPoolExhausted"` | db-connection-exhaustion |
| `error: "OOM command not allowed"` on `idempotency:` keys | redis-memory-exhaustion |
| `OOMKilled` / restarts | memory-leak-oom-kill |
| `x509: certificate has expired` | tls-certificate-expiry |
| `no such host` / `connection refused` | dns-resolution-network-partition |
| RPS 2–3× baseline with `DEADLINE_EXCEEDED` | retry-storm-cascading-failure |
| Onset right after a release | bad-deployment-config-drift |

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
level:"ERROR" and service:("payment-api" or "payment-service")
```

Query DSL (rank the error signatures):
```json
{
  "size": 0,
  "query": {
    "bool": {
      "filter": [
        { "terms": { "service": ["payment-api", "payment-service"] } },
        { "term": { "level": "ERROR" } },
        { "range": { "timestamp": { "gte": "now-30m" } } }
      ]
    }
  },
  "aggs": {
    "by_service": {
      "terms": { "field": "service" },
      "aggs": {
        "by_exception": { "terms": { "field": "exception", "size": 5 } },
        "by_error": { "terms": { "field": "error", "size": 5 } }
      }
    },
    "per_minute": { "date_histogram": { "field": "timestamp", "fixed_interval": "1m" } }
  }
}
```

Also include payment-service WARN logs with `component:"redis-cache"`. Idempotency write failures there turn into 5xx.

## Root Causes

Ranked from most to least likely:

1. **DB pool exhaustion.** `configs/payment-service.yaml: database.pool.max_connections: 10`, with `resilience.postgres.retries: 0`, so every acquire timeout is a 5xx. Confirm: `ConnectionPoolExhausted` dominates the errors.
2. **Redis OOM on idempotency writes.** `cache.keyspaces.idempotency.required: true` together with `configs/redis.yaml: redis.memory.maxmemory: 512mb` / `volatile-lru` and `customer_profile.ttl_seconds: 0`. Confirm: OOM errors with `key` prefix `idempotency:`.
3. **Bad deploy / config drift.** Confirm: the error onset is within 15 minutes of a rollout, and the version label changed.
4. **payment-service pod crash or OOMKill.** Confirm: the restart counter rises.
5. **TLS, DNS or network failure.** Confirm: connection-level errors with no app exceptions.

## Remediation Steps

### Immediate mitigation

1. If a release went out in the last hour: roll back (`helm rollback payment-service`), then investigate.
2. Otherwise apply the immediate mitigation from the runbook that matches the dominant error signature.
3. If the 5xx are caused by retries amplifying load, reduce payment-api retries (see retry-storm-cascading-failure).
4. Post a status page update if the 5xx rate stays above 2% for more than 10 minutes.

### Permanent fix

Apply the fix from the matching runbook. The combined fix for the two most likely causes:

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
-    max_connections: 10            # per replica
+    max_connections: 30            # per replica, within 97 usable postgres connections
@@
     customer_profile:
       key_prefix: "customer:profile:"
-      ttl_seconds: 0               # 0 = no expiry
+      ttl_seconds: 3600
```

```diff
--- configs/redis.yaml
+++ configs/redis.yaml
-    maxmemory: 512mb
+    maxmemory: 1200mb
```

- Add an SLO burn-rate alert: 14.4× burn over 1 hour on `http_5xx_rate_percent > 0.5`.
- Rollback: Helm rollback of payment-service. Redis `CONFIG SET maxmemory 512mb`.

## Verification

- `http_5xx_rate_percent{service="payment-api"} < 0.5` for 30 minutes.
- The ERROR aggregation query shows no dominant signature, and baseline noise only.
- `api_p95_latency_ms < 300`, with no pod restarts.
