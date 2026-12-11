"""Raw Alertmanager webhook payload (version 4).

Reference: https://prometheus.io/docs/alerting/latest/configuration/#webhook_config
Unknown fields are ignored so newer Alertmanager versions don't break parsing.
"""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

_RAW_CONFIG = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)


class AlertmanagerAlert(BaseModel):
    model_config = _RAW_CONFIG

    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: AwareDatetime = Field(alias="startsAt")
    ends_at: AwareDatetime | None = Field(default=None, alias="endsAt")
    generator_url: str | None = Field(default=None, alias="generatorURL")
    fingerprint: str | None = None

    @field_validator("labels")
    @classmethod
    def _require_alertname(cls, labels: dict[str, str]) -> dict[str, str]:
        if not labels.get("alertname", "").strip():
            raise ValueError("labels.alertname is required")
        return labels


class AlertmanagerWebhook(BaseModel):
    model_config = _RAW_CONFIG

    version: str | None = None
    truncated_alerts: int = Field(default=0, alias="truncatedAlerts")
    group_key: str | None = Field(default=None, alias="groupKey")
    status: Literal["firing", "resolved"]
    receiver: str | None = None
    group_labels: dict[str, str] = Field(default_factory=dict, alias="groupLabels")
    common_labels: dict[str, str] = Field(default_factory=dict, alias="commonLabels")
    common_annotations: dict[str, str] = Field(default_factory=dict, alias="commonAnnotations")
    external_url: str | None = Field(default=None, alias="externalURL")
    alerts: list[AlertmanagerAlert] = Field(min_length=1)

    @field_validator("truncated_alerts")
    @classmethod
    def _reject_truncated(cls, value: int) -> int:
        # Partial batches would silently drop alerts (RULES §4.3); don't set max_alerts on the receiver.
        if value != 0:
            raise ValueError("batch was truncated by Alertmanager (max_alerts); refusing a partial batch")
        return value
