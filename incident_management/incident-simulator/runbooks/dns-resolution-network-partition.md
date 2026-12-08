# DNS Resolution Failure and Network Partition

| Field | Value |
|---|---|
| Runbook ID | dns-resolution-network-partition |
| Severity | SEV1 |
| Services | payment-api, payment-service, postgres, redis |
| Owner | payments-core |
| Related runbooks | high-5xx-error-rate, retry-storm-cascading-failure, tls-certificate-expiry, redis-cache-stampede |

## Symptoms

- Sudden errors at the connection level, not from the application: `UnknownHostException`, `no such host`, `connection refused`, `connection timed out`, `No route to host`.
- payment-service cannot reach `postgres.payments.svc.cluster.local` or `redis.payments.svc.cluster.local`. `db_active_connections` drops to about 0 while `db_pool_pending_requests` rises.
- `redis_cache_hit_ratio_percent` collapses (reads fall back to postgres), and idempotency writes fail, so `http_5xx_rate_percent` spikes.
- Often limited to one node or AZ (partial partition). Only some pods are affected.
- Note: DNS and network metrics come from standard exporters (CoreDNS, node_exporter, blackbox_exporter).

## Diagnostic Queries

### Metrics (PromQL)

```promql
# CoreDNS errors and latency
sum by (rcode) (rate(coredns_dns_responses_total{rcode!="NOERROR"}[5m]))
histogram_quantile(0.99, sum by (le) (rate(coredns_dns_request_duration_seconds_bucket[5m])))
up{job="coredns"}

# Blackbox TCP probes to dependencies
probe_success{job="blackbox-tcp", instance=~"postgres.*:5432|redis.*:6379"}

# Network errors on nodes
rate(node_network_receive_errs_total[5m]) + rate(node_network_transmit_errs_total[5m])
rate(node_netstat_TcpExt_TCPTimeouts[5m])

# Domain impact
db_active_connections{service="payment-service"}
db_pool_pending_requests{service="payment-service"}
redis_cache_hit_ratio_percent{service="redis"}
http_5xx_rate_percent{service="payment-api"}
```

### Logs (Elasticsearch)

Index pattern: `logs-payments-*`

KQL:
```
level:"ERROR" and (exception:("UnknownHostException" or "ConnectException" or "NoRouteToHostException") or message:("no such host" or "connection refused" or "i/o timeout"))
```

Query DSL:
```json
{
  "size": 0,
  "query": {
    "bool": {
      "filter": [
        { "term": { "level": "ERROR" } },
        { "range": { "timestamp": { "gte": "now-30m" } } }
      ],
      "should": [
        { "terms": { "exception": ["UnknownHostException", "ConnectException", "NoRouteToHostException"] } },
        { "match_phrase": { "message": "no such host" } },
        { "match_phrase": { "message": "connection refused" } },
        { "match_phrase": { "message": "i/o timeout" } }
      ],
      "minimum_should_match": 1
    }
  },
  "aggs": {
    "by_service": { "terms": { "field": "service" } },
    "by_host": { "terms": { "field": "host.name", "size": 20 } }
  }
}
```

If `by_host` shows a few hosts only, it is a node-local issue. If all hosts are affected, it is cluster DNS or the dependency itself.

## Root Causes

Ranked from most to least likely:

1. **CoreDNS overloaded or crashlooping** (ndots:5 search-path amplification, conntrack exhaustion). Confirm: `coredns_dns_responses_total{rcode="SERVFAIL"}` spike, and CoreDNS pod restarts. Rule out: `nslookup postgres.payments.svc.cluster.local` succeeds from an affected pod.
2. **Dependency endpoint gone** (postgres or redis pod not ready, so the Service has no endpoints and connections are refused). Confirm: `kubectl get endpoints -n payments postgres redis` is empty.
3. **NetworkPolicy or security-group change** blocking 5432/6379. Confirm: a recent policy change, and TCP probes fail while DNS resolves.
4. **Node or AZ network partition.** Confirm: errors concentrated on hosts in one AZ, and node network error counters rising.
5. **Config pointing at the wrong host.** `configs/payment-service.yaml: database.host` / `cache.redis.host` drifted. Confirm: the logged host differs from the topology (see bad-deployment-config-drift).

## Remediation Steps

### Immediate mitigation

1. From an affected pod: `nslookup postgres.payments.svc.cluster.local` and `nc -zv postgres.payments.svc.cluster.local 5432`. This separates DNS from connectivity.
2. If CoreDNS is the problem: `kubectl -n kube-system rollout restart deploy/coredns` and scale it up (`kubectl scale --replicas=4`).
3. If it is node/AZ local: cordon and drain the affected nodes so pods reschedule.
4. If a NetworkPolicy change is the cause: revert it (`kubectl apply` the previous manifest from git).
5. Lower payment-api retries during the event to avoid a retry storm when connectivity returns.

### Permanent fix

- Use FQDNs with a trailing dot, or set `dnsConfig.options: ndots: 2`, to cut search-path lookups. Deploy NodeLocal DNSCache.
- Enable the redis circuit breaker so redis unreachability degrades instead of blocking:

```diff
--- configs/payment-service.yaml
+++ configs/payment-service.yaml
 resilience:
   postgres:
-    retries: 0
+    retries: 1                     # one retry on connect errors only, not on statement errors
   redis:
     retries: 1
     circuit_breaker:
-      enabled: false
+      enabled: true
```

- Spread payment-service across AZs with 2 or more replicas (DB budget: 2 × pool ≤ 97).
- Rollback: Helm rollback of payment-service. A CoreDNS scale-up is safe to keep.

## Verification

- `probe_success == 1` for postgres and redis from all nodes, and CoreDNS SERVFAIL rate about 0.
- `db_active_connections > 0` and `db_pool_pending_requests == 0`.
- `http_5xx_rate_percent < 0.5`, with no connection-level errors for 30 minutes.
