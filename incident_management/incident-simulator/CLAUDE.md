# CLAUDE.md — incident-simulator

This file provides guidance to Claude Code (claude.ai/code) when working in `incident_management/incident-simulator/`. Project-wide conventions are in [../CLAUDE.md](../CLAUDE.md).

## Purpose

Generates deterministic telemetry (Prometheus metrics and Elasticsearch-style JSON logs) for incident scenarios, plus the system context (topology, configs, runbooks) that RCA and remediation agents read. Each run goes through a healthy baseline, then a degradation ramp, then the incident.

Two modes:
- **Batch** (default): computes a whole timeline in about a second, writes files, exits.
- **Live** (`--live`): runs until Ctrl+C in a repeating cycle (3 min healthy, 1 min incident by default). It serves current values on a Prometheus `/metrics` endpoint (port 9100) and bulk-indexes logs into Elasticsearch (`logs-payments-live`). The stack is in `../docker-compose.yml` and `../infra/`.

Scenarios: `db-pool-exhaustion`, `redis-memory-exhaustion`.

## Commands

Run all commands from `incident-simulator/`.

```bash
pip install -r requirements.txt                      # only dependency: pyyaml
python -m simulator --list                           # scenarios and default timelines
python -m simulator --scenario all                   # writes to output/ (gitignored)
python -m simulator --scenario db-pool-exhaustion --duration 90 --baseline 30 --ramp 10 --step 15 \
    --start 2026-12-08T10:00:00Z --seed 42 --output-dir output --metrics-format both
python -m simulator --scenario all --output-dir sample-output   # regenerate committed samples
docker compose -f ../docker-compose.yml up -d        # Prometheus, Alertmanager, Elasticsearch, Kibana
python -m simulator --live --scenario all            # live: alternates db / redis incidents, Ctrl+C to stop
python -m simulator --live --scenario db-pool-exhaustion --healthy-seconds 60 --incident-seconds 30 --no-es
python -m unittest -v                                # full test suite (stdlib, no pytest needed)
python -m unittest tests.test_simulator.CliTest.test_custom_timeline   # single test
```

Env-var defaults are in `simulator/config.py`: `SIM_SEED`, `SIM_DURATION_MINUTES`, `SIM_STEP_SECONDS`, `SIM_OUTPUT_DIR`, `SIM_CONFIGS_DIR`, and for live mode `SIM_LIVE_STEP_SECONDS` (5), `SIM_LIVE_HEALTHY_SECONDS` (180), `SIM_LIVE_INCIDENT_SECONDS` (60), `SIM_METRICS_HOST`, `SIM_METRICS_PORT` (9100), `SIM_ELASTICSEARCH_URL`, `SIM_ELASTICSEARCH_INDEX`.

## Structure

- `topology/services.yaml`: dependency graph, ports, owners, critical paths, SLOs.
- `configs/`: service configs with **deliberate misconfigurations** that the scenarios depend on. The simulator reads them (`simulator/configs.py`), so pool size and maxmemory in the generated telemetry follow these files. If you change a config value, regenerate `sample-output/` and rerun the tests.
- `runbooks/`: runbooks with a fixed section structure (Symptoms / Diagnostic Queries / Root Causes / Remediation Steps). The tests enforce that structure.
- `simulator/`
  - `timeline.py`: baseline → ramp → incident clock.
  - `metrics.py`: `MetricSpec` and series generation. Each metric gets its own RNG, seeded from `(seed, scenario, metric)`.
  - `scenarios/base.py`: the shared metric catalog (all metrics, at healthy values) and `LogEmitter`.
  - `scenarios/<name>.py`: overrides for degraded metrics, log generation driven by the per-tick metric values, and `ground_truth()`.
  - `live.py`: live mode. Each cycle is generated up front by the batch code (baseline = healthy period, no ramp) and then played back against the wall clock. `MetricsRegistry` + `serve_metrics` provide `/metrics`. `ElasticsearchSink` installs an index template (priority 200, so `logs-payments-*` doesn't become a data stream) and then uses `_bulk`, buffering while ES is down. Counters carry over between cycles so they stay monotonic. Each cycle's answer key is appended to `output/live/incidents.ndjson`.
  - `runner.py`: writes `metrics.prom` (OpenMetrics; `promtool tsdb create-blocks-from openmetrics`), `metrics.json` (Prometheus query_range matrix), `logs.ndjson`, `manifest.json`, and `ground_truth.json`.
- `tests/test_simulator.py`: checks spec values, log schemas, determinism, OpenMetrics format, and runbook structure.
- `tests/test_live.py`: live playback with a fake clock, the `/metrics` endpoint, the ES sink against a stub server, and that `../infra/prometheus/alert_rules.yml` uses real metrics. Its `db_alert`/`redis_alert` helpers mirror the rule expressions, so update both together.

## Rules

- Output must stay deterministic. Use only the RNGs passed in, never the global `random` module or the wall clock. The one exception is `live.py`, which reads the wall clock (injectable as `clock`/`sleep` for tests) only for timestamps and pacing.
- `output/live/incidents.ndjson` is an answer key like `ground_truth.json`. Don't send it to Elasticsearch or the agents.
- `ground_truth.json` is the eval answer key. Never include it in agent inputs, and keep `manifest.json` / `alert` free of root-cause hints.
- To add a scenario: subclass `Scenario`, override metrics in `metric_catalog`, register it in `scenarios/__init__.py`, and add its spec values to `SPEC` in the tests.
