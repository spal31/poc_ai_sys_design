# incident-ingestion: code guide

This guide covers every source file and folder in `incident-ingestion/` (tests excluded), what each one does, and how they work together. For rules and conventions see [RULES.md](RULES.md). For commands, configuration, API contracts and wire formats see [CLAUDE.md](CLAUDE.md).

## The big picture

One alert travels through three stages. All three are implemented.

```
 Alertmanager / Kibana
        │  POST /api/v1/ingestion/webhooks/{source}                 api/webhook_routes.py
        ▼
 ┌──────────────────────── IngestionService.ingest (services/) ───────────────────────┐
 │ 1 normalize_source ─► 2 get_adapter ─► 3 adapter.adapt   (adapters/, schemas/)      │
 │ 4 ValidationService      business rules, all violations reported together           │
 │ 5 NormalizationService   priority P1-P4, resource, signal type, trimmed names, UTC  │
 │ 6 EnrichmentService      environment, team / runbook from a service catalog         │
 │ 7 IncidentRepository.save_batch   ── ONE transaction ──────────────────────────┐   │
 └─────────────────────────────────────────────────────────────────────────────────┼───┘
                                                                                   ▼
        PostgreSQL:  incidents (read model)  +  outbox_events (add_outbox_event)   same COMMIT
                                                  │
        OutboxPublisher worker (messaging/)       │ claim_batch ─► publish ─► mark_published
                                                  ▼
                        Kafka topic incident.signals (key = signal_id) ─► incident-agents (future)

 Read side:  GET /api/v1/incidents[/{id}] ─► IncidentService ─► IncidentRepository.get / search

 Infrastructure as files:  provisioning/sql/*.sql, kafka/topics.json, kafka/consumer_groups.json
```

1. **Normalization** (adapters) turns a source-specific payload into `CanonicalIncident`. It is pure: no I/O, and the clock is injected.
2. **Service layer** applies business rules, derives the canonical attributes and stores the result. The orchestrator only sequences the steps. Every rule lives in its own service.
3. **Outbox relay** moves events reliably from PostgreSQL to Kafka. The ingestion service writes an event row in the same transaction as the incident. A separate worker publishes those rows and marks them published only after the broker acknowledges.
4. **HTTP API** translates requests and errors. It holds no business logic.

## Dependency graph between modules

An arrow means "imports".

```
api/*_routes.py ──► core/dependencies.py ──► services/*
        └──► adapters (error types), repositories.incident_repository (IncidentQuery)

main.py ──► api/*, services/*, core/config.py, repositories/incident_repository.py (lazily)

services/ingestion_service.py ──► adapters, messaging/events.py, repositories/incident_repository.py (protocol),
        │                         services/{validation,normalization,enrichment,errors}
        └─ validation / enrichment ──► services/normalization_service.py (shared vocab), core/config.py

repositories/incident_repository.py ──► repositories/outbox_repository.py (add_outbox_event), messaging/events.py
repositories/*_repository.py ──► provisioning/__init__.py (SQL loader), core/config.py, pg8000 (lazy)

adapters/__init__.py ──► adapters/base.py ──► schemas/canonical.py
        ├──► adapters/prometheus.py ─────────────► schemas/prometheus.py
        └──► adapters/elasticsearch.py ──────────► schemas/elasticsearch.py

messaging/outbox_publisher.py ──► messaging/events.py, core/config.py (OutboxSettings)
        │  (inside main() only)
        ├──► messaging/kafka_producer.py ──► kafka, provisioning (TopicSpec), core/config.py, messaging/events.py
        └──► repositories/outbox_repository.py

provisioning/apply.py ──► provisioning/__init__.py, core/config.py, messaging/kafka_producer.py (lazy), pg8000 (lazy)
```

`messaging/` and the outbox repository still don't know about `CanonicalIncident`: the envelope's `payload` is just a JSON object. The ingestion service puts `incident.model_dump(mode="json")` in it.

---

## Folder by folder

### `schemas/`: data contracts (Pydantic v2)

These models define what the component accepts and what it emits.

| File | What it contains | Used by |
|---|---|---|
| [schemas/canonical.py](schemas/canonical.py) | **`CanonicalIncident`**, the only type that leaves ingestion. It is frozen and uses `extra="forbid"`. Validators convert every datetime to UTC and check that `ended_at` is set only on resolved incidents and is not earlier than `started_at`. Also defines the enums `AlertSource` (`prometheus`, `elasticsearch`), `IncidentStatus` (`firing`, `resolved`), `Severity`, `Priority` (`P1`-`P4`) and `SignalType` (`metric`, `log`, `trace`, `event`). Since schema v2 the model also carries four optional fields filled by the service layer: `priority`, `environment`, `resource` and `signal_type` (adapters leave them `None`). `Severity.from_label` maps free-form labels such as `crit`, `p2` or `warn` onto the enum, with `UNKNOWN` as the fallback. `make_incident_id(source, source_alert_id, episode)` returns a sha256 id that is the same for the firing and resolved notifications of one episode and changes when the alert re-fires. `SCHEMA_VERSION = "2"` must be bumped on any field change. | adapters, services, repositories, API |
| [schemas/prometheus.py](schemas/prometheus.py) | Raw Alertmanager webhook v4 models: `AlertmanagerWebhook` (the batch) and `AlertmanagerAlert` (one alert). camelCase JSON keys are mapped through aliases (`startsAt` → `starts_at`). It requires `labels.alertname` and rejects truncated batches (`truncatedAlerts > 0`) rather than silently dropping alerts. Unknown fields are ignored. | `adapters/prometheus.py` |
| [schemas/elasticsearch.py](schemas/elasticsearch.py) | Raw Kibana webhook models: `KibanaAlertPayload` holding `KibanaRule`, `KibanaAlert` and `KibanaContext`. Kibana bodies are mustache templates, so validators handle template quirks: `rule.tags` may arrive as a comma-separated string, and an empty `flapping` string means `False`. | `adapters/elasticsearch.py` |
| [schemas/\_\_init\_\_.py](schemas/__init__.py) | Re-exports the public names so callers can write `from schemas import CanonicalIncident`. | callers |

### `adapters/`: source payload → `CanonicalIncident`

This folder uses the Adapter pattern, with a template method in the base class.

| File | What it contains |
|---|---|
| [adapters/base.py](adapters/base.py) | **`AlertAdapter[RawT]`**, the abstract base. Its `adapt(payload)` method is the template method: <br>1. `parse(payload)` validates a dict, JSON string or bytes into the subclass's `raw_model`. <br>2. `normalize(raw)` (abstract, implemented by each subclass) maps it to `list[CanonicalIncident]`. <br>Any Pydantic `ValidationError` from either step becomes a **`PayloadValidationError`**. Payload values are stripped from it, and keys under free-form dicts (`labels`, `annotations` and so on) are redacted to `<key>`, so secrets or PII in alerts never reach logs. `now()` reads the injected `Clock` and rejects naive datetimes. Also defines the error hierarchy `AdapterError` → `PayloadValidationError`, `UnknownSourceError`, and the default clock `utc_now`. |
| [adapters/prometheus.py](adapters/prometheus.py) | **`PrometheusAdapter`**. Produces one `CanonicalIncident` per alert in the batch. `source_alert_id` is the alert `fingerprint`, or a hash of the sorted labels when it's missing. The episode key is `startsAt`. Title, description, service, team and runbook come from labels or annotations with fallbacks (`summary`→`title`, `service`→`job`). Go's zero time (year 1) in `endsAt` becomes `None`, and `ended_at` is only set when the alert is resolved. |
| [adapters/elasticsearch.py](adapters/elasticsearch.py) | **`ElasticsearchAdapter`**. Produces exactly one incident. `source_alert_id = "rule.id:alert.id"` and the episode key is `alert.uuid`. Rule tags of the form `key:value` become labels, and the `severity:`, `service:`, `team:` and `runbook:` tags fill the matching canonical fields. The incident is resolved when `status == "recovered"` or `action_group == "recovered"`. Kibana exposes no alert start time, so `date` is used for `started_at` (and for `ended_at` on recovery). |
| [adapters/\_\_init\_\_.py](adapters/__init__.py) | The **registry**. `ADAPTERS` maps each `AlertSource` to its adapter class. `get_adapter(source, clock=utc_now)` returns an adapter instance, or raises `UnknownSourceError`. This is the only entry point callers should use. |

**Call flow for one Alertmanager webhook:**

```
get_adapter("prometheus")                       → PrometheusAdapter(clock)
  .adapt(body_bytes)                            (base.py)
     .parse(body_bytes)                         → AlertmanagerWebhook   (schemas/prometheus.py)
     .normalize(webhook)                        (prometheus.py)
        for each alert: CanonicalIncident(...) (schemas/canonical.py validates)
            incident_id = make_incident_id(PROMETHEUS, fingerprint, startsAt)
            received_at = self.now()
  ← list[CanonicalIncident]   or raises PayloadValidationError
```

### `core/`: cross-cutting configuration

| File | What it contains |
|---|---|
| [core/config.py](core/config.py) | Four frozen dataclasses, each with `from_env(env=os.environ)` and `__post_init__` validation, so a bad env var fails at startup rather than on the first message. <br>• **`KafkaSettings`**: bootstrap servers, client id, topic name and partitions, timeouts. `max_publish_seconds` gives the worst-case time of one publish (max_block + delivery + 1 s). <br>• **`PostgresSettings`**: connection details. The password is excluded from `repr`. <br>• **`OutboxSettings`**: poll interval, batch size, lease length, max attempts, backoff base and max, and whether to create the schema at startup. <br>• **`IngestionSettings`**: business-rule tuning: default environment, future-timestamp skew, resolved-event max age and the webhook body size limit (`INGEST_*` env vars). <br>Small helpers (`_str`, `_int`, `_float`, `_bool`) parse env vars and fall back to defaults that match `../docker-compose.yml`. |
| [core/dependencies.py](core/dependencies.py) | FastAPI `Depends` providers (`get_ingestion_service`, `get_incident_service`, `get_settings`). They read from `app.state`, so tests inject fakes through `create_app()` with no monkeypatching. |

### `messaging/`: the broker side of the outbox

| File | What it contains |
|---|---|
| [messaging/events.py](messaging/events.py) | The **broker-neutral contract**, with no Kafka imports. <br>• **`EventEnvelope`**: `event_id` (UUID, assigned once and never regenerated), `event_type`, `signal_id` (the partition key), `occurred_at` (normalized to UTC), `payload` (a JSON object) and `schema_version`. `to_dict()` is the wire form. <br>• **`OutboxRecord`**: a claimed row, holding the envelope, its insertion `sequence` and its `attempts`. <br>• **`PublishReceipt`**: the topic, partition and offset the broker acked. <br>• **`EventPublisher`** protocol: `publish(envelope) -> PublishReceipt`, which blocks until the broker acks. <br>• Errors: `PublishError` → `TransientPublishError` (retry later) or `PermanentPublishError` (dead-letter now). |
| [messaging/kafka_producer.py](messaging/kafka_producer.py) | The **only module that imports `kafka`**. `KafkaEventProducer` implements `EventPublisher`: <br>• creates the `KafkaProducer` lazily, so brokers being down at startup only causes a transient error; <br>• `serialize_envelope` writes deterministic JSON (sorted keys, compact), so a retry sends identical bytes; <br>• `message_key` uses `signal_id`, and `message_headers` adds `event_id`, `event_type`, `schema_version` and `content_type`; <br>• `producer_config` fixes `acks=all` and idempotence on; <br>• maps errors: oversized or invalid records and unserializable payloads are permanent, everything else is transient; <br>• `ensure_topic()` creates the topic at startup if it's missing (shape from `KAFKA_TOPIC_*` env vars); <br>• `create_topics(settings, specs)` creates every topic declared in `provisioning/kafka/topics.json` and reports which were new. Existing topics are never altered. The producer and admin clients are injectable factories so tests can fake them. |
| [messaging/outbox_publisher.py](messaging/outbox_publisher.py) | The **relay worker**. It depends only on `messaging/events.py` and two protocols: `OutboxRepository` (defined here) and `EventPublisher`. <br>• `OutboxPublisher.run_once()` claims a leased batch, publishes each record, and then marks it published (on ack), schedules a retry with backoff (transient error), or marks it failed (permanent error or `max_attempts` reached). If one event of a signal fails transiently, later events of that signal in the batch are released unpublished so they can't overtake it. If the lease is about to expire, the rest of the batch is released. <br>• `run_forever(stop)` loops `run_once` and survives database and broker outages with exponential backoff. <br>• `backoff_delay()` is capped exponential backoff with 50–100 % jitter. <br>• `main()` is the composition root and the only place the concrete `KafkaEventProducer` and `PostgresOutboxRepository` are imported. It reads settings, creates the table and topic, installs SIGINT/SIGTERM handlers and runs the loop. Run it with `python -m messaging.outbox_publisher`. |
| [messaging/\_\_init\_\_.py](messaging/__init__.py) | Re-exports the contract and the worker. It deliberately does **not** re-export `kafka_producer`, so `import messaging` never loads Kafka. |

### `repositories/`: persistence

| File | What it contains |
|---|---|
| [repositories/outbox_repository.py](repositories/outbox_repository.py) | PostgreSQL storage for the outbox, with two sides: <br>• **Write side, `add_outbox_event(cursor, envelope)`**: inserts using the *caller's* cursor and never commits, so the event commits or rolls back together with the domain change. `ON CONFLICT (event_id) DO NOTHING` makes it idempotent and returns `False` for a duplicate. <br>• **Relay side, `PostgresOutboxRepository`**: implements the `OutboxRepository` protocol. Each method is its own short transaction. `claim_batch` takes `pg_advisory_xact_lock`, then leases due pending rows in id order with `FOR UPDATE SKIP LOCKED`, skipping any row whose earlier sibling (same `signal_id`) is still backing off or leased. `mark_published` stores the Kafka partition and offset. `schedule_retry`, `mark_failed` and `release` only touch rows this worker still holds the lease on. On any error it drops the connection and reconnects on the next call. <br>• `schema_ddl()` loads `provisioning/sql/001_outbox_events.sql` (renaming the table if asked). Row lifecycle: `pending → published`, or `pending → failed` (dead letter). <br>The driver is `pg8000`, imported lazily. Any DB-API driver using `%s` placeholders works through the `connect` argument. |
| [repositories/incident_repository.py](repositories/incident_repository.py) | The incident read model and the atomic write. <br>• **`IncidentRepository`** protocol: `save_batch`, `get`, `search`. Services depend on this, and tests use `tests/fakes.py::InMemoryIncidentRepository`. <br>• **`PostgresIncidentRepository.save_batch(items)`** takes `(incident, envelope)` pairs and, in **one transaction**, calls `add_outbox_event` and then upserts the incident. A duplicate `event_id` skips the incident write (`DUPLICATE`). The upsert keeps the first-seen `started_at` (the column overrides the stored document on read) and never changes a `resolved` row (`UNCHANGED`). Outcomes are `CREATED`, `UPDATED`, `UNCHANGED`, `DUPLICATE`. <br>• `get(incident_id)` and `search(IncidentQuery)` return `CanonicalIncident`s rebuilt from the JSONB `document` column. Filters are bound parameters (never interpolated), and `LIKE` wildcards in the text filter are escaped. Results are newest first with a total count for pagination. <br>• **`IncidentQuery`** validates the filters: limit 1-200, offset >= 0, `started_after <= started_before`. <br>• `schema_ddl()` loads `provisioning/sql/002_incidents.sql`. |
| [repositories/event_repository.py](repositories/event_repository.py) | *Empty scaffold.* Intended for storing raw or received events. |

### `services/`: business logic

Services take their collaborators by injection and do no HTTP and no SQL. Errors raised here carry field names and rule codes, never payload values.

| File | What it contains |
|---|---|
| [services/ingestion_service.py](services/ingestion_service.py) | **`IngestionService.ingest(source, payload)`**, the orchestrator. It implements no rule itself: it identifies the source (`normalize_source`), gets the adapter, parses, calls validation, normalization and enrichment, then builds one `EventEnvelope` per incident (`event_type="signal.received"`, `signal_id=incident_id`, `payload=incident.model_dump(mode="json")`) and calls `repository.save_batch`. Returns an `IngestionResult` with one outcome per incident. The batch is all-or-nothing. Storage errors become `PersistenceError` with the driver message dropped (it can contain row values). <br>`make_event_id` is a UUIDv5 of `incident_id | status | event time`. A webhook retry or an Alertmanager repeat yields the same id, so the outbox treats it as a duplicate. |
| [services/validation_service.py](services/validation_service.py) | **`ValidationService.validate(incidents)`** checks the business rules and raises one `BusinessValidationError` listing every `Violation(index, field, code, message)`. Rules: payload has alerts, service present, environment valid (or a valid default), severity supported (not `unknown`), source event id present, no future timestamps beyond the skew, no stale **resolved** events, and enough diagnostic evidence (description, annotation or generator URL). "Now" is each incident's `received_at`, so it needs no clock. Firing alerts are never stale, because Alertmanager re-sends long-running alerts with their original `startsAt`. |
| [services/normalization_service.py](services/normalization_service.py) | **`NormalizationService.normalize(incident)`**, pure. Sets `priority` (critical→P1, high/error→P2, warning→P3, info→P4), `resource` (first of the resource labels, lower-cased), `signal_type` (label or source default), trims names, lower-cases `service`/`team`, and forces UTC. Also exports the shared vocabulary used elsewhere: `normalize_source` (`alertmanager`→`prometheus`, `kibana`→`elasticsearch`), `canonical_environment` (`prod`→`production`, ...), `priority_for`, `to_utc_iso`. |
| [services/enrichment_service.py](services/enrichment_service.py) | **`EnrichmentService.enrich(incident)`** sets `environment` (label, else `INGEST_DEFAULT_ENVIRONMENT`) and fills a missing `team` or `runbook_url` from an injected `service → ServiceContext` catalog (empty by default). It never overwrites what the source supplied. |
| [services/incident_service.py](services/incident_service.py) | **`IncidentService`**, the read side: `get(id)` raises `IncidentNotFoundError`, `search(IncidentQuery)` returns an `IncidentPage`. Repository failures become `PersistenceError`. |
| [services/errors.py](services/errors.py) | `IngestionError` → `BusinessValidationError` (with `Violation`s), `PersistenceError`, `IncidentNotFoundError`. |
| [services/\_\_init\_\_.py](services/__init__.py) | Re-exports the public names. |
| [services/deduplication_service.py](services/deduplication_service.py) | *Empty scaffold.* Dedup today is only the deterministic outbox `event_id`. |

### `api/` and `main.py`: HTTP

| File | What it contains |
|---|---|
| [api/webhook_routes.py](api/webhook_routes.py) | `POST /api/v1/ingestion/webhooks/{source}`. Checks the body size, then runs the service in a thread pool (the DB driver is synchronous) and maps errors: `UnknownSourceError`→404, `PayloadValidationError`→400, `BusinessValidationError`→422, `PersistenceError`→503, too large→413. Success is **202** with the outcome per incident. |
| [api/incident_routes.py](api/incident_routes.py) | `GET /api/v1/incidents/{incident_id}` (200 or 404) and `GET /api/v1/incidents` with filters (`status`, `severity`, `priority`, `service`, `team`, `environment`, `source`, `started_after`, `started_before`, `q`) and `limit`/`offset` pagination. Bad parameters are 422. |
| [main.py](main.py) | `create_app()` factory. With no arguments it wires the production objects (`PostgresIncidentRepository` shared by both services, creating the `incidents` table at startup unless `INGEST_CREATE_SCHEMA=false`). Tests pass fake services instead. Run it with `uvicorn main:create_app --factory`. Also serves `/healthz`. The outbox worker keeps its own entry point. |

### `provisioning/`: infrastructure declared as files

| File | What it contains |
|---|---|
| [provisioning/sql/001_outbox_events.sql](provisioning/sql/001_outbox_events.sql), [002_incidents.sql](provisioning/sql/002_incidents.sql) | The tables and indexes, all `IF NOT EXISTS`, applied in filename order. New tables or changes go in a new numbered file. |
| [provisioning/kafka/topics.json](provisioning/kafka/topics.json) | Declared topics (name, partitions, replication factor, config). Currently `incident.signals`. |
| [provisioning/kafka/consumer_groups.json](provisioning/kafka/consumer_groups.json) | Consumer groups and their topics. Kafka creates a group on first join, so this is the registry of names. Loading fails if a group uses an undeclared topic. |
| [provisioning/\_\_init\_\_.py](provisioning/__init__.py) | Loaders and specs only (`TopicSpec`, `ConsumerGroupSpec`, `load_topics`, `load_consumer_groups`, `load_statements`, `split_statements`). No driver imports. `load_statements(file, table, default_table=...)` renames a table and its index names for throwaway test tables. |
| [provisioning/apply.py](provisioning/apply.py) | `python -m provisioning.apply [sql\|kafka\|all]`. Runs each SQL file in its own transaction, creates the topics through `messaging.kafka_producer.create_topics`, and validates the consumer-group file. Idempotent. |

The worker and the API can still auto-create tables and the topic at startup. Both paths use the same SQL files. After running `provisioning.apply`, turn the auto-create settings off.

### Root files

| File | Purpose |
|---|---|
| [Dockerfile](Dockerfile) | *Empty.* Services run on the host by project convention. |
| [requirements.txt](requirements.txt) | Runtime dependencies: `pydantic>=2.7`, `kafka-python>=3.0`, `pg8000>=1.31`, `fastapi>=0.115`, `uvicorn>=0.30`. |
| [requirements-dev.txt](requirements-dev.txt) | The runtime dependencies plus `pytest` and `httpx` (FastAPI's `TestClient`). |
| [pytest.ini](pytest.ini) | Points pytest at `tests/` and adds `-ra`. |
| [RULES.md](RULES.md) | Mandatory standards: the contract, the adapter pattern, purity, error redaction, style, tests, boundaries and messaging. |
| [CLAUDE.md](CLAUDE.md) | Component guide: commands, field mapping tables, outbox guarantees, env var reference, Kibana connector template. |
| `tests/` | Not covered file by file. pytest suites, `tests/fakes.py` (in-memory incident repository) and JSON fixtures in `tests/fixtures/`. |

---

## How the pieces fit together end to end

One Alertmanager notification, start to finish:

1. Alertmanager POSTs the webhook to `/api/v1/ingestion/webhooks/prometheus`. The route reads the body and hands it to `IngestionService.ingest`.
2. The service gets the adapter and parses. A malformed payload raises `PayloadValidationError` (HTTP 400, and the error is already safe to log). A business-rule failure raises `BusinessValidationError` (HTTP 422, listing every violated rule). Nothing has been stored yet.
3. Each incident is normalized (priority, resource, signal type) and enriched (environment, team, runbook), then paired with an `EventEnvelope` whose `event_id` is deterministic.
4. `save_batch` opens **one** database transaction that, for every incident, inserts the outbox row and upserts the incident, then commits. Either everything is written or nothing is (HTTP 503, safe to retry). A notification already seen is reported as `duplicate` and writes nothing.
5. The route answers **202** with the outcome of each incident.
6. Separately, the `OutboxPublisher` worker claims the row, publishes it through `KafkaEventProducer` to `incident.signals` (key `signal_id`), waits for `acks=all`, and marks it `published`.
7. `incident-agents` will consume the topic and **dedupe on `event_id`**, because delivery is at-least-once. Anyone can read the stored incidents through the two GET endpoints.

### Key design choices

- **Ports and adapters.** The worker depends on protocols (`OutboxRepository`, `EventPublisher`). Kafka and Postgres are plugged in only in `main()`, which is why the worker tests run with in-memory fakes.
- **Pure normalization.** Adapters do no I/O and read time only from the injected clock, so their output is deterministic and easy to test.
- **No direct publishing.** Request handlers never talk to Kafka. The outbox guarantees that an event exists if and only if the state change committed.
- **Stable identity.** `incident_id` is derived deterministically from the alert, and `event_id` is derived from the incident, status and event time. Together they make retries and duplicates safe downstream.
- **Thin orchestrator, one rule per service.** `IngestionService` only sequences steps. Validation, normalization and enrichment are separate, pure, independently tested classes.
- **Thin HTTP layer.** Routes only translate exceptions to status codes, so the same rules apply to any future transport.
- **Declarative infrastructure.** Tables, topics and consumer groups are files under `provisioning/`. The Python loads them and never inlines DDL.
