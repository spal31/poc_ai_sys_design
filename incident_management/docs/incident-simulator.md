# Incident Simulator

The incident simulator is a deterministic generator of Prometheus metrics and Elasticsearch logs for a small payments system. It produces realistic incident telemetry, plus the system context (topology, configs, runbooks) that RCA agents reason over, and an answer key (`ground_truth`) that the eval component scores agent output against.

Code lives in [`incident-simulator/`](../incident-simulator/). This document covers what it simulates, how the code is organized, how batch and live mode work, and how incidents reach Prometheus, Alertmanager and Elasticsearch.

---

## 1. What it simulates

### The system

Four services, defined in [`topology/services.yaml`](../incident-simulator/topology/services.yaml):

```
external clients
      │ HTTPS
      ▼
 payment-api  (Go edge gateway, :9102 metrics)
      │ gRPC, timeout 5000ms, retries 2
      ▼
 payment-service  (Java, :9103 metrics)
      ├── TCP ──► postgres  (primary store, :9187 exporter)
      └── RESP ─► redis     (cache + idempotency keys, :9121 exporter)
```

The simulator stands in for all four. Each metric carries the `service`, `instance` and `job` labels of the service it belongs to, so in Prometheus it looks like four separate scrape targets.

### The deliberate misconfigurations

The YAML files in [`configs/`](../incident-simulator/configs/) look like real production configs, but they contain the root causes the agents are expected to find:

| File | Setting | Problem |
|---|---|---|
| `payment-service.yaml` | `database.pool.max_connections: 10` | Far too small for 64 worker threads |
| `payment-service.yaml` | `jobs.settlement_batch.uses_request_pool: true`, `parallelism: 16` | The batch job competes with online traffic for those 10 connections |
| `payment-service.yaml` / `postgres.yaml` | `statement_timeout_ms: 0` / `statement_timeout: 0` | Slow queries can hold connections indefinitely |
| `payment-service.yaml` | `cache.keyspaces.customer_profile.ttl_seconds: 0` | Profiles never expire |
| `redis.yaml` | `maxmemory: 512mb` with a `2Gi` container limit | Low memory ceiling |
| `redis.yaml` | `maxmemory-policy: volatile-lru` | Only keys *with* a TTL can be evicted, so profiles can't be |
| `payment-service.yaml` | `idempotency.required: true` on the same Redis instance | A cache problem becomes a payment failure |

The generator reads these values at run time (for example, the pool size and Redis `maxmemory`), so metrics saturate at exactly the configured limits. Change the YAML and the telemetry changes with it.

### The scenarios

| Scenario | Trigger | Root cause | Alert |
|---|---|---|---|
| `db-pool-exhaustion` | Daily `settlement_batch` job starts | Batch shares the 10-connection request pool and runs heavy queries; online requests time out with `ConnectionPoolExhausted` | `DbConnectionPoolExhausted` |
| `redis-memory-exhaustion` | Daily customer-profile cache warm-up starts | Profiles written with no TTL under `volatile-lru` fill Redis to `maxmemory`; writes fail with `OOM command not allowed` | `RedisMemoryExhausted` |

### Supporting context

- [`runbooks/`](../incident-simulator/runbooks/): 17 structured runbooks. Some match the scenarios (`db-connection-exhaustion`, `redis-memory-exhaustion`, …). The rest are plausible but wrong for these incidents, so agents have to choose.
- [`sample-output/`](../incident-simulator/sample-output/): checked-in batch output for both scenarios, for reading without running anything.

---

## 2. Running it

All commands run from `incident-simulator/`. The only dependency is `pyyaml` (see `requirements.txt`).

```bash
python -m simulator --list                          # list scenarios and default timelines
python -m simulator --scenario all                  # batch: write files to output/<scenario>/
python -m simulator --scenario db-pool-exhaustion --duration 30 --baseline 10 --ramp 5
python -m simulator --live --scenario all           # live: stream until Ctrl+C
python -m simulator --live --scenario all --no-es   # live, metrics only
python -m unittest -v                               # tests
```

For live mode, start the infrastructure first from the project root with `docker compose up -d`. This starts Prometheus (:9090), Alertmanager (:9093), Elasticsearch (:9200) and Kibana (:5601).

### Settings

Defaults are in [`simulator/config.py`](../incident-simulator/simulator/config.py). Each can be overridden by an env var or a CLI flag.

| Env var | Default | Meaning |
|---|---|---|
| `SIM_SEED` | `42` | Seed for all randomness |
| `SIM_STEP_SECONDS` | `15` | Batch sample interval |
| `SIM_DURATION_MINUTES` | `60` | Batch timeline length |
| `SIM_LIVE_STEP_SECONDS` | `5` | Live sample interval (matches the Prometheus scrape interval) |
| `SIM_LIVE_HEALTHY_SECONDS` | `180` | Healthy period per live cycle |
| `SIM_LIVE_INCIDENT_SECONDS` | `60` | Incident period per live cycle |
| `SIM_METRICS_HOST` / `SIM_METRICS_PORT` | `0.0.0.0` / `9100` | Live `/metrics` bind address |
| `SIM_ELASTICSEARCH_URL` | `http://localhost:9200` | Elasticsearch for live logs |
| `SIM_ELASTICSEARCH_INDEX` | `logs-payments-live` | Must match `logs-payments-*` |
| `SIM_CONFIGS_DIR` / `SIM_OUTPUT_DIR` | `configs/` / `output/` | Input configs and output root |

Batch-only flags (`--duration`, `--baseline`, `--ramp`, `--start`) are rejected in live mode.

---

## 3. Code layout

```
simulator/
├── __main__.py        entry point for `python -m simulator`
├── cli.py             argument parsing; dispatches to batch or live
├── config.py          env vars with defaults
├── configs.py         loads configs/*.yaml; lookup() and size_to_mb() helpers
├── timeline.py        the simulation clock (baseline → ramp → incident)
├── metrics.py         MetricSpec and deterministic series generation
├── runner.py          batch mode: one scenario end to end → files
├── exporters.py       OpenMetrics, Prometheus JSON, NDJSON and JSON writers
├── live.py            live mode: /metrics server, Elasticsearch sink, playback loop
└── scenarios/
    ├── __init__.py              SCENARIOS registry (name → class)
    ├── base.py                  metric catalog, LogEmitter, Scenario base class
    ├── db_pool_exhaustion.py    scenario 1
    └── redis_memory_exhaustion.py  scenario 2
```

### How the modules depend on each other

```
__main__ ─► cli ─┬─► config, configs (SystemConfigs.load)
                 ├─► scenarios (SCENARIOS)
                 ├─► runner ─► metrics, exporters, timeline          [batch]
                 └─► live   ─► metrics, exporters (formatting), timeline  [live]

scenarios/* ─► base ─► configs, metrics, timeline
metrics ─► timeline
```

Batch and live mode share the same generation engine: scenario → `metric_specs()` → `generate_series()` → `generate_logs()`. They differ only in what happens to the output.

---

## 4. The generation engine

### 4.1 Timeline ([`timeline.py`](../incident-simulator/simulator/timeline.py))

A `Timeline(start, duration, baseline, ramp, step)` has three phases:

```
start ──baseline──► ramp_start ──ramp──► incident_start ──incident──► end
       healthy                  degrading                full incident
```

- `ticks()` returns one timestamp per `step`. One tick is one sample of every metric.
- `phase(t)` returns `baseline`, `ramp` or `incident`.
- `progress(t)` is 0.0 during the baseline, rises linearly to 1.0 through the ramp, and stays at 1.0 during the incident. It drives every metric curve.
- Construction fails unless the incident phase is non-empty (`baseline + ramp < duration`).

### 4.2 Metrics ([`metrics.py`](../incident-simulator/simulator/metrics.py))

Each metric is described by a frozen `MetricSpec`:

| Field | Meaning |
|---|---|
| `name`, `help`, `labels` | Prometheus identity |
| `baseline`, `incident` | Healthy value and fully degraded value |
| `type` | `gauge` or `counter` (counters must end in `_total`) |
| `noise` | Relative standard deviation of Gaussian jitter (gauges only) |
| `delay` | Fraction of the ramp that passes before the metric starts moving, which makes effects lag causes |
| `shape` | `linear`, `smooth` (smoothstep) or `late` (quadratic) |
| `integer`, `decimals`, `lo`, `hi` | Rounding and clamping, for example `hi=pool_size` |
| `derive` | Optional function that computes the value from other metrics at the same tick |

`generate_series(specs, timeline, seed_key)`:

1. Generates each non-derived metric with its own RNG, seeded from `"{seed_key}:{metric_name}"`. Adding or reordering metrics never changes the values of the others.
   - Gauges: `baseline + (incident − baseline) × shape(progress)`, plus noise, then clamped and rounded.
   - Counters: rise monotonically from `baseline` and reach exactly `incident` at the last tick, in jittered increments.
2. Computes derived metrics tick by tick, for example `db_pool_utilization_percent = db_active_connections / pool_size × 100`.
3. Returns `{metric_name: [(timestamp, value), ...]}`.

### 4.3 Metric catalog ([`scenarios/base.py`](../incident-simulator/simulator/scenarios/base.py))

`metric_catalog(cfg, overrides)` defines all 12 metrics at healthy values. A scenario passes `overrides` to degrade the metrics it affects. Everything else stays healthy, which gives agents signals to rule out.

| Metric | Service | Healthy | DB pool incident | Redis incident |
|---|---|---|---|---|
| `api_p95_latency_ms` | payment-api | 200 | **3500** | 180 → **900** |
| `api_requests_per_second` | payment-api | 120 | 135 (retries) | 120 |
| `http_5xx_rate_percent` | payment-api | 0.1 | **18** | 1.2 |
| `db_active_connections` | payment-service | 4 | **10** (pool size) | 6 |
| `db_pool_utilization_percent` (derived) | payment-service | 40 | **100** | 60 |
| `db_pool_pending_requests` | payment-service | 0 | **48** | 0 |
| `db_cpu_utilization_percent` | postgres | 25 | **85** | 42 |
| `redis_memory_used_mb` | redis | 200 | 200 | **512** (maxmemory) |
| `redis_memory_utilization_percent` (derived) | redis | ~39 | ~39 | **~100** |
| `redis_cache_hit_ratio_percent` | redis | 95 | 95 | **65** |
| `redis_evicted_keys_total` (counter) | redis | 0 | 0 | **25000** |
| `redis_latency_ms` | redis | 2 | 2 | **80** |

### 4.4 Logs

`LogEmitter` (in `base.py`) collects log records. Each record is stamped at a random millisecond inside its tick, and `records()` returns them sorted by time with an ISO `timestamp` (millisecond precision). It also has shared helpers: `api_success`, `api_failure`, and `background_error`, a low-rate `CardNetworkTimeout` that is present before and during every incident as a red herring.

Each scenario's `generate_logs(timeline, series, rng)` reads the already-generated metric values at every tick, so logs and metrics always agree. For example, the number of error logs scales with `http_5xx_rate_percent`.

**db-pool-exhaustion** emits:

- `INFO "Scheduled job started"` (`job=settlement_batch`, `connection_pool=shared`) at `ramp_start`. This is the trigger.
- Normal traffic: `HTTP request completed`, `Payment authorized` (with a growing `db_acquire_ms`), cache hits.
- `WARN "Connection pool near capacity"` when the pool is saturated and utilization is at least 80%.
- `ERROR exception=ConnectionPoolExhausted "Unable to acquire database connection"`, often followed by a payment-api `503`.
- Postgres slow-query `WARN`s once CPU is above 50%, including `application_name=settlement-batch` statements. Postgres checkpoint `INFO`s as background.

**redis-memory-exhaustion** emits:

- `INFO "Customer profile cache warm-up started"` (`ttl_seconds=0`) at `ramp_start`. This is the trigger.
- `INFO "Warm-up batch written"` until memory is at least 98% full, then `ERROR "Customer profile cache warm-up aborted"` with `error="OOM command not allowed"`.
- Cache hit and miss logs that follow the hit-ratio metric.
- `WARN "Redis command latency above threshold"` when latency is above 20 ms.
- Once memory is full: `WARN "Redis cache write failed"` (cache-aside writes are skipped) and `ERROR "Idempotency key write failed"` with `error="OOM command not allowed"`, followed by a payment-api `500`.

### 4.5 Ground truth

Each scenario's `ground_truth(timeline)` returns the answer key: trigger (time, event, evidence), root cause with `config_refs`, contributing factors, propagation path, key evidence (metrics and log signatures), red herrings, expected runbooks, and expected remediations (`file`, `key`, `current`, `proposed`, `rationale`).

> **`ground_truth` must never be given to agents. Only eval may read it.** The scenario's `alert` text is deliberately symptom-level and does not reveal the root cause.

### 4.6 Determinism

All randomness comes from `random.Random` instances seeded from strings that combine the seed, the scenario name, and (in live mode) the cycle number. The same seed produces byte-identical batch output, which `DeterminismTest` verifies. In live mode, values repeat between runs and only the timestamps follow the wall clock.

---

## 5. Batch mode

`cli.main()` → `runner.build_timeline()` → `runner.run()` for each requested scenario.

`build_timeline()` uses CLI values where given and falls back to the scenario's own defaults:

| Scenario | Default start | Baseline | Ramp |
|---|---|---|---|
| `db-pool-exhaustion` | 2026-12-08T10:00:00Z | 25 min | 5 min |
| `redis-memory-exhaustion` | 2026-12-08T11:00:00Z | 20 min | 10 min |

`run()` writes `output/<scenario>/`, using [`exporters.py`](../incident-simulator/simulator/exporters.py):

| File | Content | Consumer |
|---|---|---|
| `metrics.prom` | OpenMetrics text with explicit timestamps. Can be backfilled with `promtool tsdb create-blocks-from openmetrics` | Prometheus / ingestion |
| `metrics.json` | Same shape as a Prometheus `/api/v1/query_range` response (`resultType: matrix`) | Ingestion / agents |
| `logs.ndjson` | One JSON log record per line, time-ordered | Ingestion / agents |
| `ground_truth.json` | Answer key | **Eval only** |
| `manifest.json` | Scenario, alert text, timeline phases, file list, metric list, log counts per `service:level`, pointers to context dirs | Everyone |

`--metrics-format openmetrics|json|both` controls which metric files are written.

---

## 6. Live mode

Live mode plays scenarios back in real time in a repeating cycle: healthy for `healthy_s`, then one scenario's incident for `incident_s`. With `--scenario all`, cycles alternate between the scenarios. It runs until Ctrl+C or until `--cycles` cycles have completed.

### 6.1 Startup (`cli.live_main`)

1. Creates a `MetricsRegistry` and starts `serve_metrics()`, an HTTP server on a daemon thread serving `GET /metrics` on port 9100.
2. Creates the log sink: `ElasticsearchSink`, or `NullSink` with `--no-es`.
3. Calls `run_live()`. On exit, it shuts the HTTP server down.

### 6.2 Planning a cycle (`plan_cycle`)

Each cycle is generated in full before it is played, using the batch engine with a special timeline:

- `start` is the end of the previous cycle (the first cycle starts now)
- `baseline = healthy_s`, **`ramp = 0`**, `duration = healthy_s + incident_s`, `step = 5s`

Because the ramp is zero, `progress()` jumps from 0 to 1 at `incident_start`, so metrics change in one step. The seed key is `"{seed}:{scenario}:live:{cycle_number}"`.

`_record_incident()` appends the cycle's timing and ground truth to `output/live/incidents.ndjson`. This is the live-mode answer key for eval. It is never sent to Elasticsearch.

### 6.3 Playback (`run_live`)

For each tick `t` in the cycle:

1. **Wait** until the wall clock reaches `t`.
2. **Publish metrics:** take the precomputed values for this tick, add `counter_offsets` (the final counter values of earlier cycles, so `_total` counters never reset, as Prometheus expects), and call `registry.set()`.
3. **Ship logs:** `flush_before(t)` sends every pending log whose timestamp is earlier than `t`. Because logs are stamped inside their tick, each tick's logs are shipped on the next tick, about 5 s later. Logs are never sent before their timestamp.

On Ctrl+C, it flushes logs up to the current time and stops.

### 6.4 Metrics → Prometheus (pull)

The simulator does not push metrics. Prometheus scrapes them.

- `MetricsRegistry` holds the latest value of each metric behind a lock, because the HTTP thread reads while the playback loop writes. `render()` produces the Prometheus text exposition format:

  ```
  # HELP db_pool_utilization_percent Checked-out connections as a percent of pool size
  # TYPE db_pool_utilization_percent gauge
  db_pool_utilization_percent{instance="payment-service:9103",job="payment-service",service="payment-service"} 100
  ```

- [`infra/prometheus/prometheus.yml`](../infra/prometheus/prometheus.yml) scrapes `host.docker.internal:9100` every 5 s. `honor_labels: true` keeps the simulator's `service`, `instance` and `job` labels instead of replacing them with the scrape target's.

### 6.5 Alerts (Prometheus → Alertmanager)

[`infra/prometheus/alert_rules.yml`](../infra/prometheus/alert_rules.yml) defines one alert per scenario, evaluated every 5 s:

| Alert | Expression | `for` |
|---|---|---|
| `DbConnectionPoolExhausted` | `db_pool_utilization_percent >= 80 and db_pool_pending_requests > 0` | 15s |
| `RedisMemoryExhausted` | `redis_memory_utilization_percent >= 95` | 15s |

Each alert fires only during its own scenario. During the Redis incident, the DB pool reaches only 60% utilization with no pending requests, so the DB alert stays quiet. During the DB incident, Redis memory stays at about 39%.

Once a condition has held for 15 s, Prometheus sends the alert to Alertmanager (:9093). [`infra/alertmanager/alertmanager.yml`](../infra/alertmanager/alertmanager.yml) has no receiver yet, so alerts are only visible in the Alertmanager UI and at `/api/v2/alerts`. incident-ingestion is expected to add a webhook receiver there.

### 6.6 Logs → Elasticsearch (push)

`ElasticsearchSink.send(records)`:

1. Appends the records to an in-memory buffer, capped at 50,000 records. The oldest are dropped first, with a warning.
2. On the first successful contact, runs `PUT /_index_template/incident-simulator-logs`. The template:
   - matches `logs-payments-*` with priority 200, which overrides Elasticsearch's built-in `logs-*-*` data-stream template (that template would require an `@timestamp` field);
   - sets 1 shard and 0 replicas;
   - maps `timestamp` as `date`; `service`, `level`, `component`, `exception` and `error` as `keyword`; and `message` as `text` with a `.keyword` subfield.
3. Sends the whole buffer as one `POST /_bulk` request (NDJSON: an `{"index":{"_index":"logs-payments-live"}}` action line followed by each record).
4. If Elasticsearch is unreachable, warns once, keeps the buffer, and retries on the next tick. When it comes back, the backlog is sent. Documents that Elasticsearch rejects are reported on stderr.

Example documents in `logs-payments-live`:

```json
{"timestamp":"2026-12-08T10:03:01.412Z","service":"payment-service","level":"ERROR",
 "exception":"ConnectionPoolExhausted","message":"Unable to acquire database connection",
 "timeout_ms":3000,"pool_size":10,"active_connections":10}

{"timestamp":"2026-12-08T10:07:02.871Z","service":"payment-service","level":"ERROR","component":"redis-cache",
 "message":"Idempotency key write failed","error":"OOM command not allowed",
 "operation":"SET","key":"idempotency:pay_3fa9c1d2e0"}
```

Useful Kibana (KQL) queries:

- `exception : "ConnectionPoolExhausted"`
- `error : "OOM command not allowed"`
- `level : "ERROR" and not exception : "CardNetworkTimeout"`

### 6.7 One live cycle, end to end (default settings)

```
t=0–180s  healthy: pool ~40%, Redis ~39%, logs = traffic + rare CardNetworkTimeout
t=180s    incident_start: trigger log; registry now reports the incident values
t≈185s    Prometheus scrape sees the new values; incident logs reach Elasticsearch
t≈200s    condition has held 15s → alert FIRING → Alertmanager
t=240s    next cycle starts healthy → values recover → alert resolves
          (with --scenario all, this cycle runs the other scenario)
```

---

## 7. Tests

Tests are in [`incident-simulator/tests/`](../incident-simulator/tests/), use stdlib `unittest`, and need no external services.

- **`test_simulator.py`**: metric progression matches each spec; counters are monotonic and reach their target; unaffected subsystems stay healthy; values respect config limits; incident log schemas; baseline logs are healthy; logs are time-ordered; OpenMetrics format; ground truth points at real config keys and runbooks; same seed gives byte-identical output; CLI timeline validation; runbook structure.
- **`test_live.py`**: uses a fake clock, a recording registry and a recording sink. Covers cycle scheduling; metrics published every step; alert conditions hold only during the matching incident; counters stay monotonic across cycles; logs are sent once and never early; error logs appear only during incidents. Also covers the `/metrics` endpoint format, the Elasticsearch sink against a stub server (template install, bulk index, buffering while unreachable), and the alert rules referencing real metrics.

Run them from `incident-simulator/`:

```bash
python -m unittest -v
python -m unittest tests.test_live.ElasticsearchSinkTest
```

---

## 8. Extending

### Adding a scenario

1. Create `simulator/scenarios/<name>.py` with a `Scenario` subclass. Set `name`, `title`, a symptom-only `alert`, `default_start`, `default_baseline_minutes` and `default_ramp_minutes`.
2. `metric_specs()`: call `metric_catalog(self.cfg, overrides)` and degrade only the affected metrics. Use `delay` so effects lag causes.
3. `generate_logs()`: use `LogEmitter`. Emit a trigger log at `ramp_start`, read metric values per tick, and keep healthy-phase errors as background noise.
4. `ground_truth()`: reference real config keys (via `lookup`) and existing runbooks.
5. Register the class in `scenarios/__init__.py`.
6. Add an alert to `infra/prometheus/alert_rules.yml`, and tests.

### Adding a metric

Add it to `metric_catalog()` with healthy values. Because each metric has its own seeded RNG, existing metric values don't change. If a new alert depends on it, check that it stays below the alert threshold in the other scenarios.
