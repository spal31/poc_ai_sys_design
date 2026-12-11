# CLAUDE.md — incident-ingestion

This file provides guidance to Claude Code (claude.ai/code) when working in `incident_management/incident-ingestion/`. Project-wide conventions are in [../CLAUDE.md](../CLAUDE.md). The coding and architecture standards in [RULES.md](RULES.md) are **mandatory**. Read them before changing `schemas/` or `adapters/`.

## Purpose

Takes in alert payloads from monitoring sources and normalizes them into one canonical shape, `CanonicalIncident`, for the agents and eval. It currently supports:

| Source | Payload | Adapter |
|---|---|---|
| `prometheus` | Alertmanager webhook v4 (batch of alerts) | `adapters/prometheus.py::PrometheusAdapter` |
| `elasticsearch` | Kibana rule webhook connector, using the body template below | `adapters/elasticsearch.py::ElasticsearchAdapter` |

Status: only the normalization layer exists. There is no HTTP endpoint, dedup, persistence or Kafka publishing yet. The empty scaffold for those layers sits at the top level: `api/`, `core/`, `services/`, `repositories/`, `messaging/`, `main.py`. `Dockerfile` is empty.

## Commands

Run from this folder (`incident-ingestion/`):

```bash
python -m pip install -r requirements-dev.txt   # pydantic + pytest
python -m pytest -v                             # full suite (no network or containers needed)
python -m pytest tests/test_prometheus_adapter.py::test_resolved_alert -v   # single test
python -c "from adapters import get_adapter; print(get_adapter('prometheus').adapt(open('tests/fixtures/alertmanager_firing.json').read()))"
```

On Windows, use `python -m pip`. The `pip` shim may not be executable.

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
| `tests/` | pytest suites per adapter, canonical schema and registry. `tests/fixtures/*.json` holds sample payloads |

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
