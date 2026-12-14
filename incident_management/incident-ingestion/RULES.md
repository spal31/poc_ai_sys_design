# RULES — incident-ingestion

These rules are mandatory for all code in `schemas/` and `adapters/` (§1–7) and in `messaging/` and the outbox repository (§5, §8). A change that breaks a rule must update this file in the same change and say why.

## 1. Contract

1. `schemas.canonical.CanonicalIncident` is the **only** type that leaves the ingestion module. Downstream code (agents, eval, storage) never sees raw source payloads.
2. `CanonicalIncident` is frozen and uses `extra="forbid"`. Adding, removing, renaming or re-typing a field is a contract change: bump `SCHEMA_VERSION` and update the field table in [CLAUDE.md](CLAUDE.md).
3. `incident_id` must be deterministic (`make_incident_id(source, source_alert_id, episode)`). The firing and resolved notifications of one **episode** must produce the same id. A re-fire of the same alert is a new episode and gets a new id: pass an episode key that is stable within an episode, such as Alertmanager `startsAt` or Kibana `alert.uuid`.
4. Every datetime on the canonical model is timezone-aware and UTC. Naive datetimes are rejected, never assumed to be UTC.
5. `ended_at` is set only for resolved incidents and is never earlier than `started_at`. The model enforces this.

## 2. Adapter pattern

1. Each source has exactly one adapter, a subclass of `adapters.base.AlertAdapter`, in `adapters/<source>.py`. It sets the class variables `source` and `raw_model`.
2. Each source has exactly one raw payload model in `schemas/<source>.py`. Adapters **always** validate into that model (`parse`) before mapping (`normalize`). Don't read unvalidated dicts and don't chain `dict.get` on raw input.
3. Raw models use `extra="ignore"`, so upstream additions don't break ingestion. Fields the adapter relies on must be declared and validated, including non-empty and timezone-aware checks.
4. Override only `normalize`. Don't override `parse` or `adapt`: they own JSON decoding and error translation.
5. Register every adapter in `adapters/__init__.py::ADAPTERS`, keyed by its `source`. Every `AlertSource` member must have an adapter, and the tests enforce this.

## 3. Purity and determinism

1. Adapters are pure functions of the payload and the injected clock. They do no I/O: no network, files, env vars, logging of payloads, or global mutable state.
2. Get the current time only from `self.now()`. Never call `datetime.now()` or `time.time()` inside an adapter.
3. Adapters never mutate their input.
4. Mapping rules (severity aliases, label fallbacks) live in code, not config, so tests pin them.

## 4. Errors

1. Only `AdapterError` subclasses may escape `adapt` or `get_adapter`: `PayloadValidationError` for bad input, `UnknownSourceError` for unregistered sources.
2. Error messages and `PayloadValidationError.errors` must **never** contain payload values or free-form payload keys (label or annotation names), because payloads can carry tokens or PII. Build errors with `PayloadValidationError.from_validation_error`, which strips input and context and redacts `loc` segments under the fields in `_FREE_FORM_KEYS`. When you add a raw model with free-form dicts, add the field's name there.
3. Validators must raise `ValueError` (which pydantic wraps), never other exception types such as `OverflowError` from timezone conversion.
4. Don't swallow errors and don't return partial results. If any alert in a batch is invalid, the whole payload is rejected, and so is an Alertmanager batch with `truncatedAlerts > 0`.

## 5. Code style

1. Target Python 3.14, the project convention, and stay runnable on 3.13 (the current local interpreter). Type hints on every function. `Any` is allowed only for the raw payload input type.
2. Runtime dependencies are stdlib, `pydantic` v2, `kafka-python` (used only in `messaging/kafka_producer.py`) and `pg8000` (imported lazily, only in `repositories/`). pg8000 is used instead of psycopg because it is pure Python and needs no libpq DLL. A new runtime dependency needs a reason in the PR and goes in `requirements.txt`. Test-only tools go in `requirements-dev.txt`.
3. Modules import with absolute, top-level paths (`from schemas.canonical import ...`), run from the `incident-ingestion/` root.
4. Keep the public surface small and re-export it from the package `__init__.py`. Leading-underscore helpers are private.

## 6. Tests

1. Use pytest. Tests live in `tests/`, with shared payloads as JSON in `tests/fixtures/`. Prometheus fixtures mirror the real rules in `../infra/prometheus/alert_rules.yml`.
2. Every adapter needs tests in three groups: **valid** (all canonical fields asserted), **edge cases** (missing optional fields, fallbacks, timezone normalisation, unknown fields, str/bytes input), and **malformed** (each required field missing or invalid, non-object payloads, invalid JSON). It also needs a test that errors don't echo payload values.
3. Use a fixed clock (`fixed_clock` fixture), never wall-clock time.
4. Tests need no network or containers.

## 7. Boundaries

1. Never read `../incident-simulator/**/ground_truth.json`. It is eval's answer key.
2. Transport (HTTP webhook), deduplication, persistence and publishing are separate layers (the `api/`, `services/`, `repositories/` and `messaging/` scaffold) that call `get_adapter(source).adapt(payload)`. They must not reach into adapter internals.
3. `api/` only parses HTTP and maps exceptions to status codes. `services/` holds every business rule and does no HTTP or SQL. `ingestion_service.py` orchestrates and implements no rule itself. Services take collaborators (repository, clock, adapter factory) by injection, and tests use fakes.
4. Service and API error bodies carry field paths and rule codes, never payload values (§4.2 applies there too).
5. Canonical schema v2 added `priority`, `environment`, `resource`, `signal_type` (all optional, default `None`) for the normalization/enrichment services. Adapters leave them `None`.

## 8a. Provisioning

Tables, topics and consumer groups are declared under `provisioning/` (SQL and JSON files) and never inlined in Python. Every SQL statement is idempotent. Schema changes go in a new numbered SQL file or an `IF NOT EXISTS`-safe edit, and a table's DDL is read only through `schema_ddl()`.

## 8. Messaging (transactional outbox)

These apply to `messaging/` and `repositories/outbox_repository.py`. The design is in [CLAUDE.md](CLAUDE.md#messaging-transactional-outbox).

1. **No direct publishing.** Domain code never calls Kafka. It writes an `EventEnvelope` with `add_outbox_event(cursor, …)` in the same transaction as the state change, and only the outbox worker publishes.
2. **Decoupling.** Only `messaging/kafka_producer.py` imports `kafka`. `messaging/outbox_publisher.py` depends on `messaging.events` and the `OutboxRepository` / `EventPublisher` protocols, and wires concrete implementations only inside `main()`. A test enforces that importing the worker loads neither `kafka` nor a DB driver.
3. **Stable identity.** `event_id` is generated once, before the domain transaction, and never regenerated: not on retry, not on republish, not on replay. Serialization is deterministic, so a retry sends byte-identical messages.
4. **Partition key.** Every signal event is keyed by `signal_id` (`EventEnvelope.partition_key`). An empty `signal_id` is rejected. Don't add a code path that publishes with another key or with no key.
5. **Ack before state.** A row moves to `published` only after `publish` has returned a broker ack (`acks=all`). `acks` is not configurable.
6. **Idempotent updates.** Every outbox state transition is guarded by `status = 'pending'`. Every transition except `mark_published` is also guarded by `locked_by = <worker>`. `add_outbox_event` is `ON CONFLICT (event_id) DO NOTHING`. Consumers must dedupe on `event_id`, because delivery is at-least-once.
7. **Error classification.** Publishers raise only `TransientPublishError` or `PermanentPublishError`. Permanent means the record itself can never be accepted. Configuration and cluster errors are transient, and `max_attempts` bounds them. Unknown exceptions are treated as transient.
8. **No payloads in logs or errors.** Log `event_id`, `event_type` and `signal_id` only. `last_error` stores the exception class and the broker message, truncated to 1000 chars, never payload content.
9. **Tests are pure.** Worker and producer tests use fakes (an in-memory repository, a fake `KafkaProducer`, injected `monotonic` and `rand`). SQL tests need real PostgreSQL and are opt-in with `OUTBOX_TEST_POSTGRES=1`.
