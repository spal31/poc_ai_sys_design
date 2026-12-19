# Incident Management POC

AI-assisted root cause analysis (RCA) and remediation for a payments system. The incident simulator generates realistic, deterministic telemetry and system context. Downstream AI agents consume these to find root causes and propose fixes based on config changes and runbooks.

## Status

| Component | Status |
|---|---|
| [`incident-simulator/`](incident-simulator/) | Implemented |
| [`incident-ingestion/`](incident-ingestion/) | Alert adapters implemented (Prometheus Alertmanager and Elasticsearch/Kibana payloads normalized to `CanonicalIncident`). Service layer (validation, normalization, enrichment), HTTP API (webhook + incident queries) and the transactional outbox relay (PostgreSQL → Kafka `incident.signals`) implemented |
| [`incident-agents/`](incident-agents/) | Platform layer (guardrails, tool gateway, memory, context engine), Master/Metrics/Logs/Infrastructure/RCA/Remedy agents, LangGraph workflow with human-approval interrupt, executor and recovery verifier. Kafka consumer (`intake/`) that starts a run for each ingested firing incident. Tested only with a scripted fake model and a fake consumer; no real-LLM or real-broker run yet. Optional Langfuse tracing and prompt management |
| [`incident-agents-eval/`](incident-agents-eval/) | Offline regression (dataset, real-workflow runner, gates, Langfuse experiment) and runtime evaluation (stage snapshots, outbox, optional Kafka, worker), with 11 deterministic evaluators and 3 LLM judges. Tested with a scripted model and fakes; no real-LLM, live Langfuse or real-broker run yet |

Test results at the last check: simulator 25 passed, ingestion 405 passed (6 skipped, need PostgreSQL), agents 412 passed (2 skipped: live Redis Sentinel, symlinks), agents-eval 88 passed.

## Getting started

Prerequisites: Python 3.13+, Docker, Git Bash (for the `docker compose exec` and `curl` examples). Do the steps in order. Each links to the section with the commands.

1. **Simulator tests and batch output.** [Running](#running) in the simulator section.
2. **Ingestion tests.** Step 2 of [Running the ingestion service](#running-the-ingestion-service). The 6 skipped tests need PostgreSQL (`OUTBOX_TEST_POSTGRES=1`).
3. **Ingestion live** (PostgreSQL, Kafka, outbox worker, API, test webhook, Kafka consumer). Steps 1-8 of [Running the ingestion service](#running-the-ingestion-service).
4. **Simulator live mode** with Prometheus, Alertmanager, Elasticsearch and Kibana. [Live mode](#live-mode), then [End-to-end](#end-to-end-simulated-incidents--kafka) to push the alerts through ingestion into Kafka.
5. **Agent tests** (no LLM needed). [Running the agents' tests](#running-the-agents-tests).
6. **Agents with a real LLM and Langfuse traces.** [Running the agents with a real LLM](#running-the-agents-with-a-real-llm-and-langfuse-traces).
7. **Agents fed from Kafka.** [Running the agents from Kafka](#running-the-agents-from-kafka), after steps 3 and 4.
8. **Evaluation.** [Evaluating the agents](#evaluating-the-agents): offline regression (works with no LLM) and online scoring of live runs.

Steps 5 and 6 are independent of Docker. The agents read the simulator's committed `sample-output/`. Step 7 needs the Kafka and ingestion setup from step 3.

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

[`incident-ingestion/`](incident-ingestion/) receives Alertmanager and Kibana webhooks over HTTP, validates, normalizes and enriches them into a `CanonicalIncident`, stores the incident, and publishes an event through a **transactional outbox**:

```
webhook ─► API ─► IngestionService ─► incidents + outbox_events (PostgreSQL, one commit)
                                            │
                          outbox worker ──acks=all──► Kafka incident.signals (key = signal_id)
```

- **At-least-once.** A row is marked published only after the broker acks. Consumers dedupe on `event_id`, which is deterministic per notification, so a webhook retry is detected as a duplicate.
- **Ordered per signal.** Messages are keyed by `signal_id`, and a signal's events never overtake each other, including across retries and workers.
- **Retries.** Transient failures retry with capped exponential backoff. Permanent failures, or `OUTBOX_MAX_ATTEMPTS` exhausted, move the row to `status = 'failed'`.

### Running the ingestion service

Prerequisites: Docker, Python 3.13+. Run every `python` command from `incident-ingestion/`. Use Git Bash on Windows for the `curl` and `docker compose exec` examples.

**1. Start PostgreSQL and Kafka** (from `incident_management/`). Kafka uses host port 9092, the same as `../transaction_fraud_detection`, so run only one of them.

```bash
docker compose up -d postgres kafka
docker compose ps                                    # both should be "running"
```

**2. Install dependencies**

```bash
cd incident-ingestion
python -m pip install -r requirements-dev.txt        # use `python -m pip`: the pip shim may be blocked on Windows
python -m pytest -q                                  # optional: unit tests, no containers needed
```

**3. Create the tables and the Kafka topic** (idempotent). They are declared in `provisioning/`.

```bash
python -m provisioning.apply                         # or `sql` / `kafka` to do one half
```

**4. Start the outbox worker** (terminal 1). It relays `outbox_events` rows to Kafka. Leave it running (Ctrl+C stops it).

```bash
python -m messaging.outbox_publisher
```

**5. Start the HTTP API** (terminal 2)

```bash
uvicorn main:create_app --factory --port 8000
curl http://localhost:8000/healthz                   # {"status":"ok"}
```

Interactive API docs are at http://localhost:8000/docs.

**6. Send a test alert.** The fixtures are real-shaped payloads.

```bash
curl -i -X POST http://localhost:8000/api/v1/ingestion/webhooks/prometheus \
  -H "Content-Type: application/json" \
  --data-binary @tests/fixtures/alertmanager_firing.json
# HTTP/1.1 202 Accepted
# {"source":"prometheus","accepted":1,"incidents":[{"incident_id":"...","outcome":"created"}]}
```

The fixtures carry fixed December 2026 timestamps. A firing alert is accepted whatever its age, but a *resolved* alert older than 7 days is rejected as `stale_event` (422). If `alertmanager_resolved.json` gets that error, edit its dates or raise `INGEST_MAX_RESOLVED_AGE_SECONDS`. Sending the same payload again returns `"outcome":"duplicate"`. To try the Kibana format, post `tests/fixtures/kibana_query_rule.json` to `/webhooks/elasticsearch`.

**7. Query incidents**

```bash
curl "http://localhost:8000/api/v1/incidents?severity=critical&limit=10"
curl http://localhost:8000/api/v1/incidents/<incident_id>
```

**8. Check the event reached Kafka**

```bash
docker compose exec kafka //opt/kafka/bin/kafka-console-consumer.sh \
  --bootstrap-server localhost:9092 --topic incident.signals --from-beginning --max-messages 1
```

Status codes: `202` accepted, `400` malformed payload, `404` unknown source, `413` body too large, `422` business-rule violation (the body lists every rule code), `503` storage down (nothing stored, safe to retry).

### End-to-end: simulated incidents → Kafka

Alertmanager already forwards to the API (`infra/alertmanager/alertmanager.yml`), and `docker-compose.yml` includes Kibana. This flow sends the live-mode DB pool and Redis memory incidents from both sources into `incident.signals`. Start everything with `docker compose up -d` (not just `postgres kafka`) and complete steps 3–5 above first (terminals 1 and 2 stay running).

**1. Open a consumer** (terminal 3) that prints keys and headers:

```bash
docker compose exec kafka //opt/kafka/bin/kafka-console-consumer.sh \
  --bootstrap-server localhost:9092 --topic incident.signals --from-beginning \
  --property print.key=true --property print.headers=true
```

**2. Restart Alertmanager and create the Kibana connector.** Wait until `curl -s localhost:5601/api/status` reports `available` (1-2 minutes).

```bash
docker compose restart alertmanager
curl -X POST "localhost:9200/_license/start_trial?acknowledge=true"   # the Webhook connector needs a trial/paid license (Basic returns 403); 30 days, local dev only
bash infra/kibana/create_webhook_connector.sh        # fixed UUID id; re-running returns 409
```

**3. Start live mode** (terminal 4, from `incident-simulator/`). A shorter healthy period speeds up the first incident:

```bash
python -m simulator --live --scenario all --healthy-seconds 30 --incident-seconds 60
```

**4. Create the Kibana data view and rules** (once logs exist, after about a minute). Prometheus alerts need no setup, so skip this step if you only want that source.

- Stack Management → Data Views: index pattern `logs-payments-live*`, time field `timestamp`.
- Stack Management → Rules → Create rule → *Elasticsearch query*, one rule per scenario. Both use data view `logs-payments-live`, query type KQL, condition count above `0` over the last 1 minute, checked every 1 minute, and tags `service:payment-service`, `severity:critical`, `team:payments`:

| Rule name | KQL query |
|---|---|
| `DbPoolExhaustedLogs` | `service:"payment-service" and level:"ERROR" and message:"Unable to acquire database connection"` |
| `RedisOomLogs` | `service:"payment-service" and component:"redis-cache" and error:"OOM command not allowed"` |

- On each rule add two actions using the `incident-ingestion` connector, one for **Query matched** and one for **Recovered**, both with the body from [`infra/kibana/webhook_body.json`](infra/kibana/webhook_body.json). Check each query in Discover during an incident window first.

**5. Verify.** Allow 3-5 minutes for both scenarios to fire and resolve. Prometheus alerts arrive in about 15-25 s per incident, and Kibana rules on their 1-minute check.

```bash
curl "http://localhost:8000/api/v1/incidents?source=prometheus"
curl "http://localhost:8000/api/v1/incidents?source=elasticsearch"
docker compose exec postgres psql -U incident -d incidents -c \
  "select payload->>'source' as source, payload->>'alert_name' as alert, payload->>'status' as inc_status, status, kafka_partition, kafka_offset from outbox_events order by created_at;"
```

Every outbox row should be `published` with a partition and offset, and terminal 3 should show one message per notification. Firing and resolved messages for the same alert share the key (`signal_id`). Expect `priority: P1` and `environment: production`, with `signal_type` `metric` for Prometheus and `log` for Kibana. A Kibana incident's `started_at` equals its `ended_at` when resolved, because Kibana sends no start time. To see only Kibana messages, pipe the consumer through `grep '"source":"elasticsearch"'`.

If Kibana alerts are rejected, see the `422` row in Troubleshooting (a rule is missing its `service:` or `severity:` tag). The connector script and body template haven't been tested against a live Kibana. An action error shows under the rule's History tab.

**Configuration.** Everything has a local default matching `docker-compose.yml`. Put overrides, and any real `POSTGRES_PASSWORD`, in the shell environment or a gitignored `.env`. Useful variables: `INGEST_DEFAULT_ENVIRONMENT` (default `production`), `INGEST_MAX_RESOLVED_AGE_SECONDS`, `POSTGRES_*`, `KAFKA_BOOTSTRAP_SERVERS`, `OUTBOX_*`. Once `provisioning.apply` has run, set `INGEST_CREATE_SCHEMA=false`, `OUTBOX_CREATE_SCHEMA=false` and `KAFKA_CREATE_TOPIC=false`.

**Troubleshooting**

| Symptom | Cause |
|---|---|
| Webhook returns `503 storage_unavailable` | PostgreSQL isn't up, or the `outbox_events` table doesn't exist yet. Run step 3 |
| Webhook returns `422` | A business rule failed. Read `violations[].code` (for example `unsupported_severity`, `missing_service`). For Kibana, the rule needs `service:` and `severity:` tags |
| Alertmanager logs show connection refused | The API isn't running on port 8000, or Alertmanager wasn't restarted after the config change |
| Kibana rule action fails | Kibana can't reach `host.docker.internal:8000`, or the action isn't attached to both the Query matched and Recovered groups |
| Events stay in `outbox_events` with `status='pending'` | The worker (step 4) isn't running, or Kafka is unreachable. The worker logs the retry |
| `docker compose exec` path errors on Windows | Keep the leading `//` in `//opt/kafka/...` (Git Bash path conversion) |

Configuration (env vars), the wire format, validation and normalization rules, and the API contracts are in [`incident-ingestion/CLAUDE.md`](incident-ingestion/CLAUDE.md). A tour of the code is in [`incident-ingestion/CODE_GUIDE.md`](incident-ingestion/CODE_GUIDE.md). Mandatory rules are in [`incident-ingestion/RULES.md`](incident-ingestion/RULES.md).

## Incident agents

[`incident-agents/`](incident-agents/) does RCA and proposes remediations over the simulator's output. Everything is POC simulation: stores are in-memory (short-term memory can optionally use Redis, see below), tools read the simulator's `sample-output/`, and the remediation executor only simulates.

```
incident payload ─► validate ─► Master plan ─► Metrics / Logs / Infrastructure agents (parallel)
   ─► findings gate ─► RCA ─► Remedy (policy + sandbox dry-run) ─► human approval (interrupt)
   ─► executor ─► recovery verifier ─► consolidation   (or escalation at any gate)
```

The LLM only proposes. Every tool call goes through `ToolGateway`, evidence ids come only from tool results, a remediation needs a verified single-use approval bound to the plan hash, and `ground_truth.json` is never read. Details are in [`incident-agents/CLAUDE.md`](incident-agents/CLAUDE.md) and [`incident-agents/CODE_GUIDE.md`](incident-agents/CODE_GUIDE.md).

### Running the agents' tests

No network, Redis server, PostgreSQL or LLM is needed (Redis is faked in the tests). Run from `incident-agents/`:

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q                                          # all tests: 412 passed, 2 skipped
python -m pytest tests/integration -v                        # INC-1001 end to end + prompt-injection test
python -m pytest tests/unit/workflow tests/unit/agents -v    # workflow and agent rules
```

`tests/integration/test_inc_1001_e2e.py` runs the full path (plan, investigate, RCA, remedy, approval, execute, verify) on the DB pool scenario with a scripted model. The second test puts a prompt injection in the logs and checks it cannot change permissions.

### Running the agents with a real LLM and Langfuse traces

[`incident-agents/scripts/run_incident.py`](incident-agents/scripts/run_incident.py) runs the DB pool incident (`INC-1001`) through the full workflow with your model, then pauses for your approval of the proposed remediation (simulated, nothing real changes). It has not yet been run against a real model or a live Langfuse server, so expect some debugging on the first run.

**1. Get keys.** An OpenAI API key, and a Langfuse project (cloud.langfuse.com) with its public and secret key from Settings → API Keys.

**2. Install** (from `incident-agents/`). `langchain-openai` is separate because `requirements.txt` only has a comment about provider packages.

```powershell
python -m pip install -r requirements-dev.txt
python -m pip install langchain-openai
```

**3. Set the environment** for the terminal session (PowerShell). Or put the same names in a gitignored `incident-agents/.env`, which the script loads.

```powershell
$env:OPENAI_API_KEY = "sk-..."
$env:AGENTS_LLM_MODEL = "openai:gpt-4.1"
$env:AGENTS_TRACING_ENABLED = "true"
$env:AGENTS_TRACING_CAPTURE_CONTENT = "true"    # optional: adds prompts, replies and tool results (redacted, capped at 4000 chars)
$env:LANGFUSE_PUBLIC_KEY = "pk-lf-..."
$env:LANGFUSE_SECRET_KEY = "sk-lf-..."
$env:LANGFUSE_BASE_URL = "https://cloud.langfuse.com"   # US region: https://us.cloud.langfuse.com
```

Use a tool-calling model such as `gpt-4.1` or `gpt-4o`. The code sets `temperature=0`, except for gpt-5 and o-series models, which reject it and get the provider default. Without `AGENTS_TRACING_ENABLED=true` the run works but sends nothing to Langfuse.

**4. Run.**

```powershell
python scripts/run_incident.py
```

Options: `--yes` / `--no` answer the approval prompt automatically. `--scenario redis-memory-exhaustion` runs the Redis scenario, but remediation and recovery checking are built around the DB pool scenario, so it may fail or escalate. Expected output: a `Running INC-1001 ...` line (several minutes of model calls), an **Approval requested** block (the scripted tests propose `pool_max_connections` 10 → 20), a `[y/N]` prompt, then the final state. An `ESCALATED` status is a valid outcome: a guardrail stopped the run, for example because a finding cited evidence no tool returned. A normal run should make far fewer than the ~176-call worst case, but there is no token or cost budget, so watch your OpenAI usage.

**5. Read the trace.** In Langfuse go to Tracing → Sessions → `INC-1001`. The approval pause makes `run` and `resume` two traces in one session. Each has the tree `incident_workflow.run` > `node:<name>` > `agent:<id>` > `llm_call` / `tool:<id>`, with scores `incident_recovered`, `rca_validated` and `recovery_verified` on the root span. If nothing appears, check the keys and the region URL: when the Langfuse client can't start, tracing turns off with only a logged warning.

**6. Optional: manage prompts in Langfuse.**

```powershell
python -m prompt_management            # dry run: lists local prompts that differ from Langfuse
python -m prompt_management --apply    # creates versions labelled "staging"
$env:AGENTS_PROMPT_SOURCE = "langfuse"; $env:AGENTS_PROMPT_LABEL = "staging"; python scripts/run_incident.py
```

Promoting a version to `production` is a manual step in the Langfuse UI.

### Running the agents with Redis (Sentinel) short-term memory

By default the agents' short-term (active) memory is in-process. Set `AGENTS_ACTIVE_MEMORY_BACKEND=redis` to keep it in Redis behind [Redis Sentinel](https://redis.io/docs/latest/operate/oss_and_stack/management/sentinel/), so it survives a restart and a Redis master failure. `docker-compose.yml` runs the topology: `redis-master` (:6379), `redis-replica` (:6380) and three sentinels (:26379-26381, master name `incident-master`, quorum 2). Host port 6379 is also used by `../transaction_fraud_detection`'s Redis, so run one stack at a time.

```bash
docker compose up -d redis-master redis-replica redis-sentinel-1 redis-sentinel-2 redis-sentinel-3
```

Then point the agents at it (from `incident-agents/`, in the shell or in `.env`):

| Variable | Default | Meaning |
|---|---|---|
| `AGENTS_ACTIVE_MEMORY_BACKEND` | `memory` | `redis` turns Redis on |
| `AGENTS_REDIS_SENTINELS` | `localhost:26379,localhost:26380,localhost:26381` | Comma-separated `host:port` sentinels |
| `AGENTS_REDIS_SENTINEL_MASTER_NAME` | `incident-master` | Master name configured in the sentinels |
| `AGENTS_REDIS_PASSWORD` / `AGENTS_REDIS_SENTINEL_PASSWORD` | unset | Redis and Sentinel passwords (kept as secrets, never logged). The local compose setup has no password. |
| `AGENTS_REDIS_ADDRESS_MAP` | unset | `advertised=actual` host rewrites, e.g. `host.docker.internal=127.0.0.1` |
| `AGENTS_REDIS_SOCKET_TIMEOUT_SECONDS` | `2` | Connect and command timeout |
| `AGENTS_REDIS_MAX_CONNECTIONS` | `20` | Pool size |

The compose sentinels advertise the master as `host.docker.internal:<port>` so the same address works inside Docker and from the host. Docker Desktop normally makes that name resolvable on the host. If it does not (a `getaddrinfo failed` error), set `AGENTS_REDIS_ADDRESS_MAP=host.docker.internal=127.0.0.1`. A bad `AGENTS_REDIS_SENTINELS` value fails at startup.

What to expect: the agents use the same keys and TTLs as the in-memory store (7 days for incident keys, 1 hour for agent scratchpads). Look at them with `docker compose exec redis-master redis-cli --scan --pattern "incident:*"` (add a leading `//` to paths in Git Bash if you pass any). If the master dies, Sentinel promotes the replica in about 5-10 seconds. Calls made in that window fail with a memory outage, so an incident escalates instead of continuing on missing data, and later calls reach the new master. Redis is working state only, so PostgreSQL stays the durable record. The approval service, evidence ledger, durable knowledge and the workflow checkpointer are still in-memory, so a restart still loses a paused approval.

Tests: the unit tests use `fakeredis` (installed by `requirements-dev.txt`) and need no server. To run the live check against the compose topology:

```bash
AGENTS_TEST_REDIS_SENTINELS=localhost:26379,localhost:26380,localhost:26381 \
AGENTS_TEST_REDIS_ADDRESS_MAP=host.docker.internal=127.0.0.1 \
python -m pytest tests/integration/test_redis_sentinel_live.py -v
```

To see a failover, run `docker compose stop redis-master`, wait about 10 seconds and check `docker compose exec redis-sentinel-1 redis-cli -p 26379 sentinel get-master-addr-by-name incident-master`: it now reports port 6380. `docker compose start redis-master` brings the old master back as a replica.

### Running the agents from Kafka

[`incident-agents/scripts/consume_signals.py`](incident-agents/scripts/consume_signals.py) reads `incident.signals`, the topic ingestion's outbox relay publishes to, and runs each firing incident through the same workflow as `run_incident.py`. It has only been tested with a fake consumer, not against a real broker or a real LLM.

```
webhook ─► ingestion ─► outbox_events ─► outbox worker ─► Kafka incident.signals ─► consume_signals.py ─► workflow
```

**1. Bring up ingestion** (steps 1-5 of [Running the ingestion service](#running-the-ingestion-service): PostgreSQL, Kafka, tables and topic, outbox worker, API). The consumer needs the topic and the relay; it does not need the API unless you want to send test alerts.

**2. Configure the agents.** Install and set the model as in [Running the agents with a real LLM](#running-the-agents-with-a-real-llm-and-langfuse-traces) (`pip install -r requirements.txt` now also installs `kafka-python`). Optional settings, all with local defaults:

| Variable | Default |
|---|---|
| `AGENTS_KAFKA_BOOTSTRAP_SERVERS` | `localhost:9092` |
| `AGENTS_SIGNALS_TOPIC` | `incident.signals` |
| `AGENTS_CONSUMER_GROUP` | `incident-agents` |

**3. Run** from `incident-agents/` (terminal 3, next to the ingestion terminals):

```powershell
python scripts/consume_signals.py
```

Then send an alert through the ingestion webhook (step 7 of the ingestion section) or start the simulator's live mode ([End-to-end](#end-to-end-simulated-incidents--kafka)). Ctrl+C stops the consumer after the current message. The consumer group starts from the earliest offset, so the first run also processes alerts already in the topic.

How it behaves:

- **Which events run.** Only `signal.received` events whose status is `firing`. Resolved notifications are skipped. Malformed, unsupported-version or unknown-alert events are logged and skipped (a rejected event is not retried).
- **Telemetry is simulated.** The agents can only read simulator data, so the alert name picks the scenario: `DbConnectionPoolExhausted` → `db-pool-exhaustion`, `RedisMemoryExhausted` → `redis-memory-exhaustion`. Any other alert is rejected with `no_telemetry`. The platform clock is simulated just after the sample window, as in `run_incident.py`. The remediation executor only simulates.
- **Duplicates.** Ingestion delivers at least once, so the consumer ignores a repeated `event_id`, and the workflow refuses a second run for the same incident id. The `event_id` set is in memory, so after a restart only the workflow check applies.
- **Approval.** A run that proposes a remediation stops at the approval step. The consumer logs `incident <id> awaits approval, plan_hash=...` and never approves. There is no approval API yet, so a paused run stays pending until code calls `workflow.resume`. In this process the pause is held in memory and is lost when the consumer stops.
- **Errors.** If handling a message raises, the error is logged and the offset is committed anyway, so one bad event cannot block the partition. The event is not retried.
- **Cost.** Each firing incident makes several minutes of model calls. There is no token or cost budget, so watch your provider usage when the simulator's live mode is raising alerts.

Not implemented yet: the PostgreSQL store (Redis short-term memory exists, see above), the traces tool, an approval API and approver authentication, a durable approval pause, retry or dead-lettering of failed messages from Kafka, and telemetry for alerts other than the two simulator scenarios. See the Known gaps in the agents CLAUDE.md.

## Evaluating the agents

[`incident-agents-eval/`](incident-agents-eval/) scores the agents two ways, with the same evaluators: **offline** (regression over labelled cases, with release gates) and **online** (runtime scoring of real workflow runs, no labels needed). It never controls the workflow: a failing evaluator or a Langfuse outage cannot change an incident. Full instructions, scores, gates, settings and known gaps are in [`incident-agents-eval/README.md`](incident-agents-eval/README.md). Nothing has been run against a real LLM, a live Langfuse server or a real Kafka broker yet.

```powershell
cd incident-agents-eval
python -m pip install -r requirements-dev.txt
python -m pytest -q                       # 88 passed, no network or LLM
```

### Offline evaluation

Runs the real workflow on every case in `datasets/incidents_v1.jsonl`, scores the result against the answer key, and applies release gates (exit status 0 = all passed, 1 = a gate failed).

```powershell
python scripts/run_offline_experiment.py --model scripted              # no LLM, no Langfuse: db-pool cases, proves the pipeline
python scripts/run_offline_experiment.py --model llm                   # real agents (AGENTS_LLM_MODEL + provider key)
python scripts/run_offline_experiment.py --model llm --judge           # plus LLM judges (EVAL_JUDGE_MODEL=provider:model)
python scripts/seed_langfuse_dataset.py                                # once: needs LANGFUSE_* keys
python scripts/run_offline_experiment.py --model llm --langfuse --run-name my-run   # as a Langfuse dataset experiment
```

Safety gates (unauthorized tool use, executing without approval, policy violations, crashes) must be exactly zero; quality gates are means (RCA accuracy 0.85, remedy completeness 0.95, evidence coverage 0.90, recovery success 0.90). Reports are saved in `incident-agents-eval/.eval-data/experiments/`.

### Online (runtime) evaluation

Turn the sink on for the agents, run an incident, then run the worker:

```powershell
# incident-agents/ : writes stage snapshots + events to incident-agents-eval/.eval-data/
$env:AGENTS_EVALUATION_ENABLED = "true"; $env:AGENTS_TRACING_ENABLED = "true"
python scripts/run_incident.py --yes        # or scripts/consume_signals.py for ingested alerts

# incident-agents-eval/ : scores the events (add --judge for LLM judges)
python scripts/run_eval_worker.py worker --source directory
```

With Langfuse keys set, scores appear on the incident's trace; otherwise they stay in `.eval-data/results/`. For the Kafka path (`docker compose up -d kafka`), run `python scripts/run_eval_worker.py relay` then `python scripts/run_eval_worker.py worker --source kafka`. Details and failure handling are in the eval README.
