# Incident Management POC

AI-assisted root cause analysis (RCA) and remediation for a payments system. The incident simulator generates realistic, deterministic telemetry and system context. Downstream AI agents consume these to find root causes and propose fixes based on config changes and runbooks.

## Status

| Component | Status |
|---|---|
| [`incident-simulator/`](incident-simulator/) | Implemented |
| [`incident-ingestion/`](incident-ingestion/) | Alert adapters implemented (Prometheus Alertmanager and Elasticsearch/Kibana payloads normalized to `CanonicalIncident`). Transactional outbox relay (PostgreSQL → Kafka `incident.signals`) implemented. No HTTP endpoint yet |
| [`incident-agents/`](incident-agents/), [`eval/`](eval/) | Not started |

## Incident simulator

### Simulated system

[`topology/services.yaml`](incident-simulator/topology/services.yaml) defines four services:

```
payment-api ──gRPC──► payment-service ──► postgres  (critical)
                                      └─► redis     (cache + idempotency keys)
```

The topology also records ports, owners, critical paths, SLOs, and links to each service's config and runbooks.

### Context artifacts for agents

| Path | Contents |
|---|---|
| [`configs/`](incident-simulator/configs/) | `payment-service.yaml`, `postgres.yaml`, `redis.yaml`, each with deliberate misconfigurations (see below) |
| [`runbooks/`](incident-simulator/runbooks/) | 17 runbooks, each with Symptoms, Diagnostic Queries (PromQL + Elasticsearch), Root Causes, and Remediation Steps. [`runbooks/README.md`](incident-simulator/runbooks/README.md) maps symptoms to runbooks |

### Scenarios

| Scenario | Trigger | Misconfiguration | Key signals (baseline → incident) |
|---|---|---|---|
| `db-pool-exhaustion` (incident at 10:30) | Settlement batch job starts and takes connections from the shared pool | `database.pool.max_connections: 10`, `jobs.settlement_batch.uses_request_pool: true`, `statement_timeout_ms: 0` | p95 latency 200 → 3500 ms, 5xx 0.1 → 18 %, pool utilization 40 → 100 %, DB CPU 25 → 85 %, `ConnectionPoolExhausted` errors |
| `redis-memory-exhaustion` (incident at 11:30) | Cache warm-up job writes customer profiles with no TTL | `maxmemory: 512mb`, `maxmemory-policy: volatile-lru`, `customer_profile.ttl_seconds: 0` | memory 200 → 512 MB, hit ratio 95 → 65 %, 25k evictions, Redis latency 2 → 80 ms, `OOM command not allowed` warnings |

Each run has three phases: a healthy baseline, a degradation ramp, then the incident. Both scenarios emit all 12 metrics. Metrics a scenario doesn't affect stay healthy, which gives agents signals to rule out.

### Output

Each run writes one folder per scenario. Committed examples are in [`sample-output/`](incident-simulator/sample-output/).

| File | Format |
|---|---|
| `metrics.prom` | OpenMetrics text with timestamps. Load into Prometheus with `promtool tsdb create-blocks-from openmetrics` |
| `metrics.json` | Same format as a Prometheus `query_range` response (matrix) |
| `logs.ndjson` | Structured JSON logs, one per line, ready for Elasticsearch bulk loading |
| `manifest.json` | Timeline, alert text, metric list, log counts |
| `ground_truth.json` | Answer key: root cause, evidence, red herrings, expected runbooks and config fixes. **Don't give this file to the agent under test** |

The same seed always produces byte-identical output.

### Running

Requires Python 3.10 or later and PyYAML. Run these from `incident-simulator/`:

```bash
pip install -r requirements.txt
python -m simulator --list
python -m simulator --scenario all                          # writes to output/ (gitignored)
python -m simulator --scenario db-pool-exhaustion --duration 90 --baseline 30 --ramp 10 \
    --step 15 --start 2026-12-08T10:00:00Z --seed 42 --output-dir output --metrics-format both
python -m unittest -v                                       # tests
```

Defaults can be overridden with the env vars `SIM_SEED`, `SIM_DURATION_MINUTES`, `SIM_STEP_SECONDS`, `SIM_OUTPUT_DIR`, and `SIM_CONFIGS_DIR`.

### Live mode

Live mode streams telemetry in real time instead of writing files. It repeats a cycle of **3 minutes healthy, then 1 minute of incident**. With `--scenario all`, the incidents alternate between DB pool exhaustion and Redis memory exhaustion.

```
python -m simulator --live
    ├── /metrics on :9100 ──scraped every 5s──► Prometheus :9090 ──alert rules──► Alertmanager :9093
    └── logs ──_bulk──► Elasticsearch :9200 (index logs-payments-live) ──► Kibana :5601
```

```bash
docker compose up -d                                   # from incident_management/
cd incident-simulator
python -m simulator --live --scenario all              # Ctrl+C to stop
```

| Where | What to look at |
|---|---|
| http://localhost:9090/alerts | `DbConnectionPoolExhausted` / `RedisMemoryExhausted` go pending → firing about 15-25 s into each incident, then resolve |
| http://localhost:9093 | Alerts received by Alertmanager |
| http://localhost:9090/graph | e.g. `db_pool_utilization_percent`, `redis_memory_utilization_percent` |
| http://localhost:5601 | Create a data view for `logs-payments-*` with time field `timestamp`, then filter on `level:ERROR` |

Options: `--healthy-seconds`, `--incident-seconds`, `--step` (default 5 s, which matches the Prometheus scrape interval), `--cycles N`, `--metrics-port`, `--es-url`, `--no-es`. If Elasticsearch is down, logs are buffered and sent once it comes back. Each cycle's answer key is appended to `output/live/incidents.ndjson` for eval.

## Incident ingestion

[`incident-ingestion/`](incident-ingestion/) normalizes Alertmanager and Kibana payloads into a `CanonicalIncident` and publishes events through a **transactional outbox**:

```
domain transaction ──► outbox_events (PostgreSQL) ──► outbox worker ──acks=all──► Kafka incident.signals
   (state + event, one commit)      poll, lease, retry/backoff, dead-letter        key = signal_id
```

- **At-least-once.** A row is marked published only after the broker acks. Consumers dedupe on `event_id`, which stays the same across retries.
- **Ordered per signal.** Messages are keyed by `signal_id`, and a signal's events never overtake each other, including across retries and workers.
- **Retries.** Transient failures retry with capped exponential backoff. Permanent failures, or `OUTBOX_MAX_ATTEMPTS` exhausted, move the row to `status = 'failed'`.

```bash
docker compose up -d postgres kafka                   # from incident_management/
cd incident-ingestion
python -m pip install -r requirements-dev.txt
python -m pytest -v                                   # unit tests, no containers needed
python -m messaging.outbox_publisher                  # run the relay (Ctrl+C to stop)
```

Configuration (env vars), the wire format and the error policy are documented in [`incident-ingestion/CLAUDE.md`](incident-ingestion/CLAUDE.md#messaging-transactional-outbox). Mandatory rules are in [`incident-ingestion/RULES.md`](incident-ingestion/RULES.md) §8.
