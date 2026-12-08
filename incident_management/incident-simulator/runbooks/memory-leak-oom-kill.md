# Memory Leak and OOM Kill

| Field | Value |
|---|---|
| Runbook ID | memory-leak-oom-kill |
| Severity | SEV2 |
| Services | payment-service, redis, payment-api |
| Owner | payments-core |
| Related runbooks | jvm-gc-pauses, redis-memory-exhaustion, high-5xx-error-rate, bad-deployment-config-drift |

## Symptoms

- Pod restarts with `Last State: Terminated, Reason: OOMKilled, Exit Code: 137`.
- Container working-set memory grows steadily over hours or days (sawtooth that never returns to baseline), then drops at the restart.
- Bursts of `http_5xx_rate_percent{service="payment-api"}` at each restart. payment-service has `replicas: 1`, so a restart is a full outage of the service.
- JVM: `java.lang.OutOfMemoryError: Java heap space` (heap leak), or an OOMKill without a Java OOM (native/off-heap leak: container limit hit before the heap limit).
- Note: metrics come from standard exporters (cAdvisor, kube-state-metrics, Micrometer).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Restarts and reason
increase(kube_pod_container_status_restarts_total{namespace="payments", container="payment-service"}[1h])
kube_pod_container_status_last_terminated_reason{namespace="payments", reason="OOMKilled"}

# Working set vs limit (alert at > 0.9)
container_memory_working_set_bytes{namespace="payments", container="payment-service"}
  / on(pod) kube_pod_container_resource_limits{namespace="payments", container="payment-service", resource="memory"}

# Leak trend: positive slope over 6h
deriv(container_memory_working_set_bytes{container="payment-service"}[6h])

# Heap vs non-heap (Micrometer)
sum by (area) (jvm_memory_used_bytes{application="payment-service"})
jvm_buffer_memory_used_bytes{application="payment-service"}
jvm_threads_live_threads{application="payment-service"}

# Redis container (fork COW during RDB save can OOM the container)
container_memory_working_set_bytes{container="redis"}
redis_memory_used_mb{service="redis"}
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
(service:"payment-service" and exception:"OutOfMemoryError") or message:"OOMKilled" or (service:"redis" and message:"Can't save in background: fork")
```

Query DSL:
```json
{
  "query": {
    "bool": {
      "filter": [ { "range": { "timestamp": { "gte": "now-24h" } } } ],
      "should": [
        { "term": { "exception": "OutOfMemoryError" } },
        { "match_phrase": { "message": "OOMKilled" } },
        { "match_phrase": { "message": "Can't save in background" } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": {
    "by_service": { "terms": { "field": "service" } },
    "per_hour": { "date_histogram": { "field": "timestamp", "fixed_interval": "1h" } }
  }
}
```

## Root Causes

Ranked from most to least likely:

1. **Container limit too close to heap.** `configs/payment-service.yaml: jvm.heap_max: 2g` plus metaspace, 64 thread stacks (`server.worker_threads`), and direct buffers (lettuce/netty) exceed the container limit. Confirm: OOMKilled with no Java `OutOfMemoryError`, and heap below max at the time of the kill.
2. **Heap leak in the application** (unbounded in-memory caches, listener registration, settlement results kept in memory). Confirm: `jvm_memory_used_bytes{area="heap"}` after GC rises monotonically, and the heap dump shows a dominant retainer.
3. **Thread leak.** Confirm: `jvm_threads_live_threads` grows without bound.
4. **Redis fork during RDB save.** `configs/redis.yaml: redis.persistence.save` with COW. If `maxmemory` is raised close to `resources.memory_limit: 2Gi`, the fork can double memory use. Confirm: OOMKill of redis at snapshot time.
5. **Regression in a new release.** Confirm: the leak slope starts at a deploy (see bad-deployment-config-drift).

## Remediation Steps

### Immediate mitigation

1. Scale payment-service to 2 replicas so a single OOMKill is not a full outage. Check the DB budget: 2 × pool ≤ 97.
2. Capture evidence before the next kill: `jcmd <pid> GC.heap_dump /tmp/heap.hprof` and `jcmd <pid> VM.native_memory summary`.
3. Temporarily raise the container memory limit (for example, from 3Gi to 4Gi) to stretch the time between kills.
4. If a recent release correlates, roll back.

### Permanent fix

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
 service:
   name: payment-service
   version: 2.14.3
-  replicas: 1
+  replicas: 2                      # 2 x (30 + 8) = 76 DB connections <= 97 usable
@@
 jvm:
   heap_max: 2g
   heap_min: 2g
   gc: G1GC
   max_gc_pause_ms: 200
+  # container memory limit must be >= heap_max + 1g; add -XX:+ExitOnOutOfMemoryError
+  # and -XX:MaxDirectMemorySize=256m to bound off-heap usage
```

- Fix the leak identified in the heap dump. Add a heap-after-GC alert at above 80% for 30 minutes.
- For redis: keep `maxmemory` at 60% or less of the container limit (1200mb of 2Gi) so the RDB fork fits.
- Rollback: Helm rollback to the previous revision. Scaling down to 1 replica is safe, but it brings back the single point of failure.

## Verification

- No OOMKilled restarts for 48 hours.
- `deriv(container_memory_working_set_bytes[6h])` is about 0 after warm-up.
- Working set below 80% of the limit at peak, and no restart-correlated 5xx spikes.
