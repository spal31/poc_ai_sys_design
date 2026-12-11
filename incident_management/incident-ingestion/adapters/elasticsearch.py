"""Elasticsearch/Kibana rule webhook -> CanonicalIncident.

Payload contract: schemas/elasticsearch.py, connector template in CLAUDE.md. Rule tags of the form
``key:value`` become labels; ``severity``, ``service``, ``team`` and ``runbook`` tags populate the matching
canonical fields.
"""

from __future__ import annotations

from adapters.base import AlertAdapter
from schemas.canonical import (
    AlertSource,
    CanonicalIncident,
    IncidentStatus,
    Severity,
    make_incident_id,
)
from schemas.elasticsearch import KibanaAlertPayload

_RECOVERED = "recovered"


class ElasticsearchAdapter(AlertAdapter[KibanaAlertPayload]):
    source = AlertSource.ELASTICSEARCH
    raw_model = KibanaAlertPayload

    def normalize(self, raw: KibanaAlertPayload) -> list[CanonicalIncident]:
        rule, alert, context = raw.rule, raw.alert, raw.context
        tag_labels = _tag_labels(rule.tags)
        resolved = raw.status == _RECOVERED or alert.action_group == _RECOVERED
        status = IncidentStatus.RESOLVED if resolved else IncidentStatus.FIRING

        # Kibana's action variables don't expose the alert's start time, so ``date`` (the time the action
        # ran) is used for started_at, and also for ended_at on recovery.
        source_alert_id = f"{rule.id}:{alert.id}"
        labels = {
            **tag_labels,
            "rule_id": rule.id,
            "rule_name": rule.name,
            "alert_id": alert.id,
            "action_group": alert.action_group,
        }
        if rule.type:
            labels["rule_type"] = rule.type
        annotations = {
            k: v
            for k, v in (("message", context.message), ("value", context.value), ("conditions", context.conditions))
            if v
        }
        severity_tag = tag_labels.get("severity")
        return [
            CanonicalIncident(
                incident_id=make_incident_id(self.source, source_alert_id, _clean(alert.uuid)),
                source=self.source,
                source_alert_id=source_alert_id,
                alert_name=rule.name,
                title=_clean(context.title) or rule.name,
                description=_clean(context.message),
                severity=Severity.from_label(severity_tag if severity_tag else alert.action_group),
                status=status,
                service=tag_labels.get("service"),
                team=tag_labels.get("team"),
                started_at=raw.date,
                ended_at=raw.date if resolved else None,
                runbook_url=tag_labels.get("runbook"),
                labels=labels,
                annotations=annotations,
                generator_url=_clean(rule.url),
                received_at=self.now(),
            )
        ]


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip() or None


def _tag_labels(tags: list[str]) -> dict[str, str]:
    """``["service:payment-api", "team:payments", "prod"]`` -> ``{"service": "payment-api", "team": "payments"}``.

    Splits on the first colon only, so values may contain colons (e.g. URLs). Tags without a colon are skipped.
    """
    labels: dict[str, str] = {}
    for tag in tags:
        key, sep, value = tag.partition(":")
        key, value = key.strip().lower(), value.strip()
        if sep and key and value:
            labels[key] = value
    return labels
