# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Status

`incident_management/` is a new project with no application code yet. Update this file (commands, architecture) as soon as code lands — don't leave the TODOs below stale.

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

- `incident-ingestion/` — takes in incident signals and normalizes them
- `incident-agents/` — LLM agents for triage and analysis
- `incident-simulator/` — synthetic incident generator
- `eval/` — evaluation of agent output quality
- `tests/` — automated tests

## Commands

TODO: build / run / lint / test commands, including how to run a single test.

## Architecture

See [docs/architecture.md](docs/architecture.md). TODO: summarize the big-picture flow here once it exists.

## Claude Code project config

- `.claude/rules/` — topic-specific rules (e.g. `testing.md`).
- `.claude/skills/add-endpoint/` — procedure for adding an API endpoint.
- `.claude/agents/code-reviewer.md` — review subagent.
- `.mcp.json` — project MCP servers (no secrets; use env-var references).
- Personal, uncommitted overrides go in `CLAUDE.local.md` and `.claude/settings.local.json`.
