# CPU Saturation and Throttling

| Field | Value |
|---|---|
| Runbook ID | cpu-saturation-throttling |
| Severity | SEV2 |
| Services | payment-service, postgres, redis, payment-api |
| Owner | payments-core |
| Related runbooks | postgres-slow-queries, jvm-gc-pauses, thread-pool-exhaustion, high-api-latency |

## Symptoms

- Latency rises across all endpoints (`api_p95_latency_ms{service="payment-api"}`) without a single failing dependency.
- Container CPU usage at its limit, and CFS throttling above 25% of periods.
- Postgres: `db_cpu_utilization_percent{service="postgres"}` above 90% on its 2 cores.
- Redis (single-threaded, `cpu_cores: 1`): `redis_latency_ms` rises when one core is saturated.
- Note: container and node metrics come from standard exporters (cAdvisor, node_exporter, kube-state-metrics).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Throttle ratio per container (alert at > 0.25 for 10m)
rate(container_cpu_cfs_throttled_periods_total{namespace="payments"}[5m])
  / rate(container_cpu_cfs_periods_total{namespace="payments"}[5m])

# Usage vs limit
sum by (container) (rate(container_cpu_usage_seconds_total{namespace="payments"}[5m]))
  / sum by (container) (kube_pod_container_resource_limits{namespace="payments", resource="cpu"})

# Node saturation
1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m]))

# Domain signals
db_cpu_utilization_percent{service="postgres"}
redis_latency_ms{service="redis"}
api_requests_per_second{service="payment-api"}
api_p95_latency_ms{service="payment-api"}

# GC CPU share in payment-service (Micrometer)
rate(jvm_gc_pause_seconds_sum{application="payment-service"}[5m])
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL (slow operations that are side effects of throttling):
```
level:"WARN" and (message:*slow* or message:*timeout* or (service:"redis" and message:"slowlog"))
```

Query DSL:
```json
{
  "size": 0,
  "query": {
    "bool": {
      "filter": [
        { "terms": { "level": ["WARN", "ERROR"] } },
        { "range": { "timestamp": { "gte": "now-30m" } } }
      ]
    }
  },
  "aggs": {
    "by_service": { "terms": { "field": "service" } },
    "per_minute": { "date_histogram": { "field": "timestamp", "fixed_interval": "1m" } }
  }
}
```

## Root Causes

Ranked from most to least likely:

1. **Postgres CPU from expensive queries.** `configs/postgres.yaml: resources.cpu_cores: 2`. Confirm: `db_cpu_utilization_percent > 90` and top statements in `pg_stat_statements` (see postgres-slow-queries).
2. **payment-service CPU limit too low for its thread count.** `configs/payment-service.yaml: server.worker_threads: 64` plus G1 GC threads contend for few cores. Confirm: throttle ratio above 0.25 on the payment-service container while node CPU is idle.
3. **GC thrash** consuming CPU. Confirm: GC pause share above 10% (see jvm-gc-pauses).
4. **Traffic surge or retry storm.** Confirm: `api_requests_per_second` well above baseline (see retry-storm-cascading-failure).
5. **Redis CPU from O(N) commands** (`KEYS`, big `SCAN` scripts, prewarm bulk writes). Confirm: `SLOWLOG GET 20` (threshold `slowlog-log-slower-than: 10000` µs).
6. **Noisy neighbour on the node.** Confirm: high node CPU while the pod's own usage is normal.

## Remediation Steps

### Immediate mitigation

1. Remove the CPU limit or raise it on throttled containers (keep the request) and roll. In Kubernetes, `kubectl set resources deploy/payment-service --limits=cpu=4` takes effect on restart.
2. If postgres is hot, cancel runaway queries and pause the settlement batch.
3. If load is the cause, rate-limit at payment-api and scale payment-service horizontally (within the DB connection budget).
4. If a noisy neighbour is the cause, cordon the node and reschedule.

### Permanent fix

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
 server:
   grpc_port: 8081
   metrics_port: 9103
-  worker_threads: 64               # concurrent request handlers
+  worker_threads: 32               # ~ 2 x pool size; fewer runnable threads per core
```

```diff
--- configs/postgres.yaml
+++ configs/postgres.yaml
 resources:
-  cpu_cores: 2
+  cpu_cores: 4
   memory: 4Gi
```

- Set the CPU request to observed p95 usage × 1.3. Prefer no CPU limit (or limit ≥ 2× request) for latency-sensitive JVMs, and set `-XX:ActiveProcessorCount` to match.
- Rollback: revert the Helm values. Postgres vertical resizing needs a restart or failover window, so schedule it.

## Verification

- Throttle ratio below 0.05 on all payments containers.
- `db_cpu_utilization_percent < 60` at peak, and `redis_latency_ms < 2`.
- `api_p95_latency_ms < 300` for 30 minutes.
