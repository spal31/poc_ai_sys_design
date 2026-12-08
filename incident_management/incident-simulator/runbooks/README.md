# Payments Runbooks Index

Operational runbooks for the synthetic payments system (`payment-api` → `payment-service` → `redis` / `postgres`, see `../topology/services.yaml`). RCA and remediation agents read these files. Every runbook has the same machine-parseable layout: a metadata table (Runbook ID, Severity, Services, Owner, Related runbooks), then `## Symptoms`, `## Diagnostic Queries` (`### Metrics (PromQL)`, `### Logs (Elasticsearch)`), `## Root Causes`, `## Remediation Steps` (`### Immediate mitigation`, `### Permanent fix`) and `## Verification`.

- Metrics: Prometheus. Simulator-emitted metrics carry a `service` label. Metrics for failure modes the simulator does not emit come from standard exporters (node_exporter, postgres_exporter, redis_exporter, Micrometer, cAdvisor, kube-state-metrics, blackbox_exporter, cert-manager).
- Logs: Elasticsearch index pattern `logs-payments-*`. Fields: `timestamp`, `service`, `level`, `message`, `exception`, `component`, `error`, `operation`, `key`, `pool_size`, `active_connections`, `timeout_ms`.
- Config fixes reference `configs/payment-service.yaml`, `configs/postgres.yaml`, and `configs/redis.yaml` by key path.

## Index

| Runbook | Primary signals | Affected services |
|---|---|---|
| [db-connection-exhaustion](db-connection-exhaustion.md) | `db_pool_utilization_percent` ≈ 100, `db_pool_pending_requests` > 0, `ConnectionPoolExhausted` | payment-service, postgres, payment-api |
| [redis-memory-exhaustion](redis-memory-exhaustion.md) | `redis_memory_utilization_percent` ≈ 100, `rate(redis_evicted_keys_total)` spike then 0, `OOM command not allowed` | redis, payment-service, payment-api |
| [high-api-latency](high-api-latency.md) | `api_p95_latency_ms` > 300 | payment-api, payment-service, postgres, redis |
| [high-5xx-error-rate](high-5xx-error-rate.md) | `http_5xx_rate_percent` > 0.5 | payment-api, payment-service, postgres, redis |
| [postgres-slow-queries](postgres-slow-queries.md) | `db_cpu_utilization_percent` > 80, `duration:` slow-query logs | postgres, payment-service |
| [postgres-lock-contention](postgres-lock-contention.md) | pool full but low DB CPU, `still waiting for ShareLock`, deadlocks | postgres, payment-service |
| [postgres-replication-lag](postgres-replication-lag.md) | `pg_replication_lag_seconds`, WAL retained by slots | postgres |
| [disk-io-saturation](disk-io-saturation.md) | `node_disk_io_time_seconds_total` ≈ 1, frequent requested checkpoints | postgres, payment-service |
| [redis-cache-stampede](redis-cache-stampede.md) | `redis_cache_hit_ratio_percent` drop together with `db_cpu_utilization_percent` rise | redis, payment-service, postgres |
| [jvm-gc-pauses](jvm-gc-pauses.md) | `jvm_gc_pause_seconds` share > 10%, sawtooth latency | payment-service, payment-api |
| [memory-leak-oom-kill](memory-leak-oom-kill.md) | OOMKilled restarts, rising working set | payment-service, redis, payment-api |
| [cpu-saturation-throttling](cpu-saturation-throttling.md) | CFS throttle ratio > 0.25, high container/DB CPU | payment-service, postgres, redis, payment-api |
| [thread-pool-exhaustion](thread-pool-exhaustion.md) | workers 64/64 busy, `RESOURCE_EXHAUSTED`, pending DB requests | payment-service, payment-api |
| [dns-resolution-network-partition](dns-resolution-network-partition.md) | `UnknownHostException`, `connection refused`, CoreDNS SERVFAIL | payment-api, payment-service, postgres, redis |
| [tls-certificate-expiry](tls-certificate-expiry.md) | `x509: certificate has expired`, `probe_ssl_earliest_cert_expiry` | payment-api, payment-service |
| [retry-storm-cascading-failure](retry-storm-cascading-failure.md) | downstream calls > 1.5× edge RPS, `DEADLINE_EXCEEDED` | payment-api, payment-service, postgres, redis |
| [bad-deployment-config-drift](bad-deployment-config-drift.md) | step change right after a rollout, running config ≠ git | payment-api, payment-service, postgres, redis |

## Symptom → runbook lookup

| If you see... | Start with |
|---|---|
| `exception: "ConnectionPoolExhausted"` / "Unable to acquire database connection"; p95 ≈ 3000 ms | db-connection-exhaustion |
| `component: "redis-cache"`, `error: "OOM command not allowed"`, `operation: "SET"` | redis-memory-exhaustion |
| Redis memory full but evictions dropped to 0 | redis-memory-exhaustion |
| Hit ratio dropped suddenly, postgres CPU rising, redis recently restarted | redis-cache-stampede |
| Postgres CPU > 80%, slow-query `duration:` logs | postgres-slow-queries |
| Pool full while postgres CPU is low, lock-wait logs | postgres-lock-contention |
| Problems starting about 10:25 (settlement batch) | db-connection-exhaustion, postgres-lock-contention |
| Problems starting about 11:20 (profile prewarm) | redis-memory-exhaustion |
| Only reporting data stale | postgres-replication-lag |
| High disk utilization / checkpoint warnings | disk-io-saturation |
| Periodic latency spikes, `Pause Full` | jvm-gc-pauses |
| Pod restarts, exit code 137 | memory-leak-oom-kill |
| Container throttled, latency up everywhere | cpu-saturation-throttling |
| All workers busy, `RESOURCE_EXHAUSTED` | thread-pool-exhaustion |
| `no such host`, `connection refused`, only some nodes affected | dns-resolution-network-partition |
| `x509` errors, hard step at an exact time, edge RPS cliff | tls-certificate-expiry |
| Load keeps growing after the trigger is gone, retries in logs | retry-storm-cascading-failure |
| Onset within 15 minutes of a deploy or config change | bad-deployment-config-drift |
| Only `api_p95_latency_ms` or `http_5xx_rate_percent` alerting, cause unknown | high-api-latency / high-5xx-error-rate (triage tables) |

## Known configuration risks (current committed configs)

| Config key | Current | Risk | Runbook |
|---|---|---|---|
| `configs/payment-service.yaml: database.pool.max_connections` | 10 | pool far below 64 worker threads; postgres has 97 usable | db-connection-exhaustion |
| `configs/payment-service.yaml: database.pool.acquire_timeout_ms` | 3000 | threads block 3 s before failing | db-connection-exhaustion, thread-pool-exhaustion |
| `configs/payment-service.yaml: server.worker_threads` | 64 | more concurrency than the pool can serve | thread-pool-exhaustion |
| `configs/payment-service.yaml: database.statement_timeout_ms` | 0 | runaway queries hold connections | postgres-slow-queries |
| `configs/payment-service.yaml: jobs.settlement_batch.uses_request_pool` | true | batch (parallelism 16) starves online traffic | db-connection-exhaustion |
| `configs/payment-service.yaml: cache.keyspaces.customer_profile.ttl_seconds` | 0 | non-evictable under volatile-lru | redis-memory-exhaustion |
| `configs/redis.yaml: redis.memory.maxmemory` | 512mb | small vs 2Gi container limit | redis-memory-exhaustion |
| `configs/redis.yaml: redis.memory.maxmemory-policy` | volatile-lru | evicts only TTL keys (sessions, idempotency) | redis-memory-exhaustion |
| `configs/postgres.yaml: postgres.timeouts.lock_timeout` / `idle_in_transaction_session_timeout` | 0 / 0 | unbounded lock waits | postgres-lock-contention |
