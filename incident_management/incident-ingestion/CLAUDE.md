# CLAUDE.md — incident-ingestion

This file provides guidance to Claude Code (claude.ai/code) when working in `incident_management/incident-ingestion/`. Project-wide conventions are in [../CLAUDE.md](../CLAUDE.md). The coding and architecture standards in [RULES.md](RULES.md) are **mandatory**. Read them before changing `schemas/` or `adapters/`.

## Purpose

Takes in alert payloads from monitoring sources and normalizes them into one canonical shape, `CanonicalIncident`, for the agents and eval. It currently supports:

| Source | Payload | Adapter |
|---|---|---|
| `prometheus` | Alertmanager webhook v4 (batch of alerts) | `adapters/prometheus.py::PrometheusAdapter` |
| `elasticsearch` | Kibana rule webhook connector, using the body template below | `adapters/elasticsearch.py::ElasticsearchAdapter` |

Status: the normalization layer and the **transactional outbox** exist: Postgres `outbox_events` → Kafka `incident.signals`, see [Messaging](#messaging-transactional-outbox). Settings are in `core/config.py`. Nothing writes to the outbox yet. There is still no HTTP endpoint, dedup, or incident persistence. These scaffold files are still empty: `api/`, `core/dependencies.py`, `services/`, `repositories/{event,incident}_repository.py`, `main.py`, `Dockerfile`.

## Commands

Run from this folder (`incident-ingestion/`):

```bash
python -m pip install -r requirements-dev.txt   # pydantic, kafka-python, pg8000 + pytest
python -m pytest -v                             # full suite (no network or containers needed)
python -m pytest tests/test_prometheus_adapter.py::test_resolved_alert -v   # single test
python -c "from adapters import get_adapter; print(get_adapter('prometheus').adapt(open('tests/fixtures/alertmanager_firing.json').read()))"

# Outbox relay (needs `docker compose up -d postgres kafka` from ..)
python -m messaging.outbox_publisher            # creates the table and topic, then polls; Ctrl+C stops
OUTBOX_TEST_POSTGRES=1 python -m pytest tests/test_outbox_repository.py -v   # SQL integration tests
```

On Windows, use `python -m pip`. The `pip` shim may not be executable. The Postgres driver is `pg8000` (pure Python) rather than psycopg: Application Control on the dev machine blocks psycopg's libpq DLL.

## Architecture

The adapters use the Adapter pattern with a template method in the base class:

```
payload (dict | JSON str | bytes)
   │  get_adapter(source)                      adapters/__init__.py (registry)
   ▼
AlertAdapter.adapt(payload)                    adapters/base.py
   ├─ parse()      → raw Pydantic model        schemas/prometheus.py | schemas/elasticsearch.py
   └─ normalize()  → list[CanonicalIncident]   adapters/<source>.py
                                               schemas/canonical.py
errors: AdapterError ← PayloadValidationError | UnknownSourceError
```

- `adapt` always returns a list, because one Alertmanager webhook batches several alerts. The Kibana adapter returns one item.
- `parse` accepts a decoded object or JSON text or bytes. It turns JSON and validation failures into `PayloadValidationError`, with payload values stripped and label/annotation keys redacted. `adapt` also wraps validation failures raised while building the canonical model.
- The clock is injected (`get_adapter(source, clock=...)`), so `received_at` is deterministic in tests.

### Module map

| Path | Contents |
|---|---|
| `schemas/canonical.py` | `CanonicalIncident`, `AlertSource`, `IncidentStatus`, `Severity` (+ `Severity.from_label` alias map), `make_incident_id`, `SCHEMA_VERSION` |
| `schemas/prometheus.py` | `AlertmanagerWebhook`, `AlertmanagerAlert` (camelCase aliases) |
| `schemas/elasticsearch.py` | `KibanaAlertPayload`, `KibanaRule`, `KibanaAlert`, `KibanaContext` |
| `adapters/base.py` | `AlertAdapter` ABC, `AdapterError`, `PayloadValidationError`, `UnknownSourceError`, `utc_now` |
| `adapters/prometheus.py`, `adapters/elasticsearch.py` | concrete adapters |
| `adapters/__init__.py` | `ADAPTERS` registry, `get_adapter` |
| `core/config.py` | `KafkaSettings`, `PostgresSettings`, `OutboxSettings`, each with `from_env()` and validation |
| `messaging/events.py` | Broker-neutral contract: `EventEnvelope`, `OutboxRecord`, `PublishReceipt`, `EventPublisher` protocol, `TransientPublishError` / `PermanentPublishError` |
| `messaging/kafka_producer.py` | `KafkaEventProducer` (the only module that imports `kafka`), `serialize_envelope`, `message_key`, `message_headers`, `producer_config` |
| `messaging/outbox_publisher.py` | `OutboxPublisher` worker, `OutboxRepository` protocol, `backoff_delay`, `main()` |
| `repositories/outbox_repository.py` | `PostgresOutboxRepository` (relay side), `add_outbox_event` (domain write side), `schema_ddl` |
| `tests/` | pytest suites per adapter, canonical schema, registry, Kafka producer, outbox worker and outbox repository. `tests/fixtures/*.json` holds sample payloads |

## Messaging (transactional outbox)

```
domain transaction (future services/)            outbox worker (python -m messaging.outbox_publisher)
  ├─ write incident state                          loop:
  └─ add_outbox_event(cursor, envelope) ──┐          1. claim_batch: lease due pending rows (Postgres)
          same COMMIT                     │          2. KafkaEventProducer.publish → wait for ack (acks=all)
                                          ▼          3. mark_published(event_id, partition, offset)
                         outbox_events (Postgres) ◄─ 4. transient error → schedule_retry (backoff)
                                                        permanent / max_attempts → mark_failed (dead letter)
                                                   ──► Kafka topic incident.signals, key = signal_id
```

`OutboxPublisher` depends only on `messaging/events.py` and two protocols: `OutboxRepository` and `EventPublisher`. Kafka and Postgres are wired in `main()`, and a test checks that importing the worker loads neither `kafka` nor a DB driver.

**Guarantees**

- **At-least-once.** A row becomes `published` only after the broker acks. A crash between the ack and the update lets the lease expire, and the row is republished. **Consumers must dedupe on `event_id`**, which is set once at enqueue and identical on every retry. It is in the JSON body and in the `event_id` header.
- **Per-signal ordering.** The Kafka key is `signal_id`, so one partition per signal. The claim query skips any row whose earlier pending sibling (same `signal_id`) is backing off or leased. Within a batch, a transient failure releases that signal's later rows unpublished. Claims are serialized with `pg_advisory_xact_lock`. The producer uses `acks=all` and idempotence, so the client's internal retries can't reorder records. A dead-lettered row stops blocking its signal.
- **Idempotent state updates.** `add_outbox_event` uses `ON CONFLICT (event_id) DO NOTHING`. `mark_published` only moves `pending` rows. `schedule_retry`, `mark_failed` and `release` also require the caller to hold the lease (`locked_by`), so a worker whose lease expired can't clobber the new holder.
- **Leases, not long transactions.** Each repository call is its own short transaction. A worker stops publishing from a batch once less than `publish timeout` remains on its lease, and releases the rest.

**Error policy** (`kafka_producer.py`): permanent = the record itself is bad (`MessageSizeTooLargeError`, `RecordListTooLargeError`, `InvalidRecordError`, payload not JSON-serializable). Everything else is transient, including ACL and unknown-topic errors, because an operator can fix those. Unexpected exceptions are retried too. `OUTBOX_MAX_ATTEMPTS` bounds every retry loop. To replay dead letters: `UPDATE outbox_events SET status='pending', attempts=0, next_attempt_at=now() WHERE status='failed' AND ...`.

**Wire format** (`incident.signals`): key `signal_id` (UTF-8). Value is compact JSON with sorted keys: `{"event_id","event_type","occurred_at" (UTC, Z),"payload","schema_version","signal_id"}`. Headers `event_id`, `event_type`, `schema_version`, `content_type`. Changing these fields means bumping `ENVELOPE_SCHEMA_VERSION`.

**Configuration** (env vars, defaults match `../docker-compose.yml`):

| Var | Default | Notes |
|---|---|---|
| `KAFKA_BOOTSTRAP_SERVERS` | `localhost:9092` | comma-separated |
| `KAFKA_CLIENT_ID` | `incident-ingestion` | |
| `KAFKA_SIGNALS_TOPIC` | `incident.signals` | |
| `KAFKA_TOPIC_PARTITIONS` / `KAFKA_TOPIC_REPLICATION_FACTOR` | `3` / `1` | used when the worker creates the topic |
| `KAFKA_CREATE_TOPIC` | `true` | create the topic at startup if missing |
| `KAFKA_REQUEST_TIMEOUT_MS` / `KAFKA_DELIVERY_TIMEOUT_MS` / `KAFKA_MAX_BLOCK_MS` | `10000` / `30000` / `10000` | delivery timeout bounds the ack wait. Max publish time = max_block + delivery + 1 s |
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_USER` / `POSTGRES_DB` | `localhost` / `5432` / `incident` / `incidents` | |
| `POSTGRES_PASSWORD` | `incident` | put real values in `.env` |
| `OUTBOX_POLL_INTERVAL_SECONDS` | `1.0` | idle wait. A full batch re-polls immediately |
| `OUTBOX_BATCH_SIZE` | `100` | |
| `OUTBOX_LEASE_SECONDS` | `120` | must exceed max publish time (41 s by default) |
| `OUTBOX_MAX_ATTEMPTS` | `10` | then `failed` |
| `OUTBOX_BACKOFF_BASE_SECONDS` / `OUTBOX_BACKOFF_MAX_SECONDS` | `1` / `300` | delay = `min(max, base·2^(n-1))`, jittered to 50–100 % |
| `OUTBOX_CREATE_SCHEMA` | `true` | run `CREATE TABLE IF NOT EXISTS` at startup |
| `LOG_LEVEL` | `INFO` | |

**Producing events from domain code** (once `services/` exists):

```python
envelope = EventEnvelope(event_id=uuid4(), event_type="signal.received", signal_id=signal_id,
                         occurred_at=incident.received_at, payload=incident.model_dump(mode="json"))
cur = conn.cursor()
try:                                   # one transaction: both rows or neither
    save_incident(cur, incident)
    add_outbox_event(cur, envelope)
    conn.commit()
except Exception:
    conn.rollback()
    raise
```

Never publish to Kafka directly from request handlers. Generate `event_id` once, before the transaction, and reuse it if the transaction is retried.

### Canonical fields (schema version 1)

`schema_version`, `incident_id` (sha256 of `source:source_alert_id@episode`, 32 hex chars. It stays the same across firing and resolved within one episode, and a re-fire gets a new id), `source`, `source_alert_id`, `alert_name`, `title`, `description`, `severity` (`critical|high|warning|info|unknown`), `status` (`firing|resolved`), `service`, `team`, `started_at`, `ended_at` (resolved only), `runbook_url`, `labels`, `annotations`, `generator_url`, `received_at`. All datetimes are UTC.

### Source mapping

| Canonical | Prometheus (per alert) | Elasticsearch/Kibana |
|---|---|---|
| `source_alert_id` | `fingerprint`, or a hash of sorted labels if absent | `rule.id:alert.id` |
| `incident_id` episode key | `startsAt` | `alert.uuid` (optional; without it, every episode of a rule/alert shares one id) |
| `alert_name` | `labels.alertname` | `rule.name` |
| `title` | annotation `summary` / `title`, else `alertname` | `context.title`, else `rule.name` |
| `description` | annotation `description` / `message` | `context.message` |
| `severity` | label `severity` | tag `severity:<x>`, else `alert.action_group` |
| `status` | alert `status` | `resolved` if `status == "recovered"` or `action_group == "recovered"` |
| `service` / `team` | labels `service` (else `job`) / `team` | tags `service:<x>` / `team:<x>` |
| `started_at` / `ended_at` | `startsAt` / `endsAt` (resolved only; Go zero time → `None`) | `date` / `date` when recovered. Kibana exposes no alert start time, so a recovered incident has `started_at == ended_at`. Consumers that upsert by `incident_id` must keep the `started_at` from the first (firing) record |
| `runbook_url` | annotation `runbook_url` / `runbook` | tag `runbook:<x>` |
| `labels` | alert labels | `key:value` tags (key lowercased, split on the first colon, last duplicate wins) plus `rule_id`, `rule_name`, `rule_type`, `alert_id`, `action_group`, which take precedence over tags |

## Wiring the sources (not done yet)

- **Alertmanager:** add a `webhook_configs` entry to `../infra/alertmanager/alertmanager.yml` (a commented example is already there) with `send_resolved: true`. Don't set `max_alerts`: truncated batches (`truncatedAlerts > 0`) are rejected.
- **Kibana:** create a Webhook connector (POST, `Content-Type: application/json`) and use this body for both the active and recovered actions. Add `service:`, `team:`, `severity:` and `runbook:` tags to the rule:

```json
{
  "rule": {"id": "{{rule.id}}", "name": "{{rule.name}}", "type": "{{rule.type}}", "tags": "{{rule.tags}}", "url": "{{rule.url}}"},
  "alert": {"id": "{{alert.id}}", "uuid": "{{alert.uuid}}", "action_group": "{{alert.actionGroup}}", "flapping": "{{alert.flapping}}"},
  "context": {"title": "{{context.title}}", "message": "{{context.message}}", "value": "{{context.value}}", "conditions": "{{context.conditions}}"},
  "date": "{{date}}",
  "kibana_base_url": "{{kibanaBaseUrl}}"
}
```

Mustache renders `{{rule.tags}}` as a comma-joined string, so `rule.tags` accepts either a JSON list or a comma-separated string. Tag values therefore can't contain commas. `flapping` is quoted so the body stays valid JSON if the variable renders empty. This template hasn't been tested against a live Kibana yet. Kibana isn't currently in `../docker-compose.yml`. Add it back before wiring this up.

## Adding a new adapter

1. Add the member to `AlertSource` in `schemas/canonical.py`. The enum is part of the contract, so bump `SCHEMA_VERSION` (RULES §1.2).
2. Create `schemas/<source>.py` with the raw payload model: `extra="ignore"`, frozen, required fields declared, timezone-aware datetimes (`AwareDatetime`). Re-export it from `schemas/__init__.py`.
3. Create `adapters/<source>.py` with `class <Source>Adapter(AlertAdapter[<RawModel>])`. Set `source` and `raw_model`, and implement only `normalize`. Use `self.now()` for `received_at` and `make_incident_id` for ids.
4. Register it in `ADAPTERS` and `__all__` in `adapters/__init__.py`.
5. Add realistic fixtures to `tests/fixtures/` and write `tests/test_<source>_adapter.py` with the valid, edge-case, malformed and no-payload-echo groups (RULES §6).
6. Update the source tables in this file and the Status line in [../CLAUDE.md](../CLAUDE.md).
7. Run `python -m pytest -v`.
