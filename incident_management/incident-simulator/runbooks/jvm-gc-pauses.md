# JVM Garbage Collection Pauses

| Field | Value |
|---|---|
| Runbook ID | jvm-gc-pauses |
| Severity | SEV2 |
| Services | payment-service, payment-api |
| Owner | payments-core |
| Related runbooks | memory-leak-oom-kill, cpu-saturation-throttling, high-api-latency, thread-pool-exhaustion |

## Symptoms

- `api_p95_latency_ms{service="payment-api"}` has periodic spikes (sawtooth) without a matching change in postgres or redis metrics.
- payment-service GC logs: `Pause Young (G1 Evacuation Pause)` or `Pause Full (G1 Compaction Pause)` longer than `jvm.max_gc_pause_ms: 200`.
- Old-gen heap stays near `jvm.heap_max: 2g` after GC (live set too large).
- Short bursts of `db_pool_pending_requests` (requests pile up during stop-the-world pauses).
- Note: the metrics below come from standard exporters (Micrometer JVM metrics on payment-service port 9103, and cAdvisor).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# Fraction of time spent in GC pauses (alert at > 0.10)
rate(jvm_gc_pause_seconds_sum{application="payment-service"}[5m])

# Max pause per cause
max by (action, cause) (jvm_gc_pause_seconds_max{application="payment-service"})

# Heap occupancy after GC (live set)
jvm_gc_live_data_size_bytes{application="payment-service"} / jvm_gc_max_data_size_bytes{application="payment-service"}

# Allocation pressure
rate(jvm_gc_memory_allocated_bytes_total{application="payment-service"}[5m])
rate(jvm_gc_memory_promoted_bytes_total{application="payment-service"}[5m])

# Correlate with user impact
api_p95_latency_ms{service="payment-api"}
db_pool_pending_requests{service="payment-service"}
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
service:"payment-service" and (message:"Pause Full" or message:"to-space exhausted" or exception:"OutOfMemoryError")
```

Query DSL:
```json
{
  "query": {
    "bool": {
      "filter": [
        { "term": { "service": "payment-service" } },
        { "range": { "timestamp": { "gte": "now-1h" } } }
      ],
      "should": [
        { "match_phrase": { "message": "Pause Full" } },
        { "match_phrase": { "message": "to-space exhausted" } },
        { "term": { "exception": "OutOfMemoryError" } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": { "per_minute": { "date_histogram": { "field": "timestamp", "fixed_interval": "1m" } } }
}
```

## Root Causes

Ranked from most to least likely:

1. **Live set close to heap max.** `configs/payment-service.yaml: jvm.heap_max: 2g`. Large in-memory results (for example, settlement batch rows at 10:25) push old-gen up. Confirm: live data size above 75% of max after GC. Rule out: live set below 50%.
2. **Memory leak.** Old-gen keeps rising across GCs. Confirm: a monotonic increase of `jvm_gc_live_data_size_bytes` over hours. See memory-leak-oom-kill.
3. **Allocation burst from too many concurrent requests.** `server.worker_threads: 64` and `max_concurrent_requests: 200` make many in-flight requests allocate at once. Confirm: the allocation rate spikes with RPS.
4. **Container CPU throttling** slows GC threads and stretches pauses. Confirm: `container_cpu_cfs_throttled_periods_total` rising (see cpu-saturation-throttling).
5. **Humongous allocations** (large byte arrays at or above half the region size). Confirm: `Humongous` in the GC logs.

## Remediation Steps

### Immediate mitigation

1. If the pauses line up with the settlement batch window, pause the batch (`jobs.settlement_batch.enabled: false`).
2. Restart the affected pod to reset a leaking heap. Capture a heap dump first if a leak is suspected: `jcmd <pid> GC.heap_dump /tmp/heap.hprof`.
3. Scale payment-service to 2 replicas to spread allocation load. Check the DB connection budget first: 2 × pool ≤ 97.

### Permanent fix

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
 jvm:
-  heap_max: 2g
-  heap_min: 2g
+  heap_max: 3g                     # keep container memory limit >= heap_max + ~1g (metaspace, threads, direct buffers)
+  heap_min: 3g
   gc: G1GC
   max_gc_pause_ms: 200
```

- Raise the container memory limit to match. Stream settlement rows (cursor or fetch size) instead of loading them all at once.
- Consider ZGC (`gc: ZGC`) on openjdk-21 if p99 pause must stay below 10 ms.
- Rollback: revert to `heap_max: 2g` with a Helm rollback. Watch for OOMKilled if the container limit was not raised (see memory-leak-oom-kill).

## Verification

- `rate(jvm_gc_pause_seconds_sum[5m]) < 0.05` and `jvm_gc_pause_seconds_max < 0.2`.
- No `Pause Full` logs for 1 hour, including the 10:25 batch window.
- `api_p95_latency_ms < 300` with no sawtooth pattern.
