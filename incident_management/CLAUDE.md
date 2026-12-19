# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Status

`incident-simulator/` is implemented. `incident-ingestion/` has its normalization layer: Pydantic schemas and Adapter-pattern adapters for Prometheus Alertmanager and Elasticsearch/Kibana payloads. It also has a transactional outbox (`messaging/`, `repositories/outbox_repository.py`, `core/config.py`): a worker relays PostgreSQL `outbox_events` rows to the Kafka topic `incident.signals`, keyed by `signal_id`, with at-least-once delivery. It also has a service layer (validation, normalization, enrichment, orchestration), `PostgresIncidentRepository` (incident + outbox written in one transaction) and a FastAPI app (`POST /api/v1/ingestion/webhooks/{source}`, `GET /api/v1/incidents[/{id}]`). Dedup is only the deterministic outbox `event_id`: `services/deduplication_service.py` is still an empty scaffold. `incident-agents/` has the deterministic platform layer (guardrails, tool gateway and tools, active/durable memory, context engine; active memory can use Redis behind Sentinel, everything else is in-memory) plus the Master/Metrics/Logs/Infrastructure/RCA/Remedy agents, a LangGraph workflow with approval interrupt, executor and recovery verifier, tested only with a scripted fake model. A Kafka consumer (`intake/`, `scripts/consume_signals.py`) starts a workflow run for each ingested firing incident. `incident-agents-eval/` has the evaluation layer (offline regression with release gates, runtime scoring of workflow runs, deterministic evaluators and LLM judges), wired to the agents through one optional workflow hook; it is the only reader of `ground_truth.json` and has not been run against a real LLM, Langfuse server or Kafka broker. Update this file as code lands; don't leave the TODOs below stale.

## Repository context

This directory lives inside the `poc_ai_sys_design` monorepo (git root is the parent directory). Sibling projects are independent POCs and are useful as references for conventions:

- `../transaction_fraud_detection/` — event-driven fraud pipeline: Kafka, Redis, Kafka Connect → Elasticsearch/Kibana, a rule-based fraud service, and an LLM fraud service (LangGraph / deepagents / langchain-openai, Langfuse tracing). See its README for the full run sequence.
- `../observability_usecase/` — FastAPI app instrumented with OpenTelemetry, exporting to an OTel Collector → Prometheus / Tempo, with Alertmanager rules.

Conventions those projects share, which this project should follow unless there's a reason not to:

- Python 3.14 (see `../transaction_fraud_detection/.python-version`); one `requirements.txt` per service.
- Infrastructure runs via `docker compose up -d`; Python services run on the host.
- Config is read from env vars with local defaults in one module (pattern: `../transaction_fraud_detection/services/shared/config.py`). Secrets go in `.env`, which is gitignored.
- Services are launched from the services root with `PYTHONPATH=.` so they can import a `shared/` package.
- On Windows Git Bash, paths inside containers need a leading `//` (e.g. `docker compose exec kafka //opt/kafka/bin/...`) to avoid MSYS path conversion.

## Components

Each folder has its own CLAUDE.md with component-specific guidance:

- `incident-ingestion/` — normalizes alert payloads (Prometheus Alertmanager, Elasticsearch/Kibana) into a `CanonicalIncident` via one adapter per source. It also relays outbox events to Kafka. Strict standards are in `incident-ingestion/RULES.md`. Adapters and outbox relay implemented.
- `incident-agents/` — LLM agents for triage and analysis. Platform layer, agents and workflow implemented (see its CLAUDE.md); real-LLM run TODO. It exposes an optional read-only `EvaluationSink` hook for the eval layer.
- `incident-simulator/` — deterministic metrics and log generator, plus the system context (topology, configs with deliberate misconfigurations, runbooks) that agents reason over. Implemented.
- `incident-agents-eval/` — evaluation of agent output quality and safety: offline regression, runtime scoring, release gates. See its CLAUDE.md and README.md. Implemented.
- `tests/` — reserved for cross-component tests. Component tests live in `<component>/tests/`.

## Commands

- Infrastructure: `docker compose up -d` from this folder starts Prometheus (:9090), Alertmanager (:9093), Elasticsearch (:9200), Kibana (:5601), PostgreSQL (:5432, ingestion outbox), Kafka (:9092, KRaft; same host port as `../transaction_fraud_detection`, so run one at a time) and a Redis master, replica and three Sentinels (:6379, :6380, :26379-26381; agent short-term memory, off unless `AGENTS_ACTIVE_MEMORY_BACKEND=redis`). Configs are in `infra/`. Prometheus scrapes the simulator's live mode at `host.docker.internal:9100`, and `infra/prometheus/alert_rules.yml` has one alert per scenario.
- incident-simulator: see [incident-simulator/CLAUDE.md](incident-simulator/CLAUDE.md) (`python -m simulator --scenario all` for batch, `python -m simulator --live --scenario all` for live, `python -m unittest -v`, run from that folder).
- incident-ingestion: see [incident-ingestion/CLAUDE.md](incident-ingestion/CLAUDE.md) (`python -m pip install -r requirements-dev.txt`, then `python -m pytest -v`, run from that folder; `python -m messaging.outbox_publisher` runs the outbox relay).
- incident-agents: see [incident-agents/CLAUDE.md](incident-agents/CLAUDE.md) (`python -m pip install -r requirements-dev.txt`, then `python -m pytest -v`, run from that folder).
- incident-agents-eval: see [incident-agents-eval/CLAUDE.md](incident-agents-eval/CLAUDE.md) (`python -m pip install -r requirements-dev.txt`, `python -m pytest -q`, run from that folder; `python scripts/run_offline_experiment.py --model scripted` for an offline run).
- Other components: TODO.

## Architecture

Intended flow: `incident-simulator` produces telemetry (`metrics.prom` / `metrics.json` / `logs.ndjson`) plus context (`topology/`, `configs/`, `runbooks/`) → `incident-ingestion` loads and normalizes it → `incident-agents` do RCA and propose config/runbook remediations → `incident-agents-eval` scores agent output against the simulator's `ground_truth.json`. Ingestion's HTTP webhook calls the adapters, then validates, normalizes and enriches before storing. Downstream, ingestion publishes through a transactional outbox (Postgres → Kafka `incident.signals`, consumers dedupe on `event_id`). The agents will consume that topic. The simulator exists in two forms: batch files, or live mode streaming into Prometheus/Elasticsearch, where Alertmanager raises `DbConnectionPoolExhausted` / `RedisMemoryExhausted`. Alertmanager has no receiver yet; ingestion would add a webhook in `infra/alertmanager/alertmanager.yml`. See [docs/architecture.md](docs/architecture.md) (still a TODO).

`ground_truth.json` is an answer key. It must never be fed to agents. Only `incident-agents-eval` may read it.

## Pre-Commit Review Policy

Before creating any Git commit containing application code changes, follow this mandatory review process.

### Step 1: Inspect changes
- Run `git status`.
- Inspect staged and unstaged diffs.
- Identify affected components and applicable project rules.

### Step 2: Specialist reviews
Invoke the following sub-agents when application code is affected:

- `architecture-reviewer`
- `security-reviewer`
- `test-engineer`
- `performance-reviewer`
- `code-quality-reviewer`
- `documentation-reviewer`

For documentation-only changes, use the documentation reviewer as appropriate.

### Step 3: Automated validation
Invoke the `pre-commit-validation` skill.

Run the configured:
- Ruff formatting and lint checks
- Pyright or configured type checker
- Relevant pytest suites
- Security and dependency checks
- Agent evaluation tests when agent behavior changes

### Step 4: Commit decision

Do not commit when:
- A critical or high-severity security issue remains unresolved.
- A required test fails.
- Unauthorized tool execution or remediation is possible.
- A critical architecture or contract violation remains unresolved.
- Required type or lint checks fail.

Report medium and low-severity findings separately.

### Step 5: Human approval
Provide a consolidated review report and wait for explicit user approval before committing.

Never automatically commit or push without user authorization.

The review must be based on the actual Git diff and observed test results. Never fabricate successful checks.

## Claude Code project config

- `.claude/rules/` — topic-specific rules (e.g. `testing.md`).
- `.claude/skills/add-endpoint/` — procedure for adding an API endpoint.
- `.claude/agents/code-reviewer.md` — review subagent.
- `.mcp.json` — project MCP servers (no secrets; use env-var references).
- Personal, uncommitted overrides go in `CLAUDE.local.md` and `.claude/settings.local.json`.
