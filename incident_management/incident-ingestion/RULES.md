# RULES — incident-ingestion

These rules are mandatory for all code in `schemas/` and `adapters/`. A change that breaks a rule must update this file in the same change and say why.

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
2. Dependencies are stdlib and `pydantic` v2 only. A new runtime dependency needs a reason in the PR and goes in `requirements.txt`. Test-only tools go in `requirements-dev.txt`.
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
