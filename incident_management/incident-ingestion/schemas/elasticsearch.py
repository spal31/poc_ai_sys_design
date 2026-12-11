"""Raw Elasticsearch/Kibana alert payload.

Kibana webhook connectors have no fixed body: the body is a mustache template written by whoever configures
the rule action. This model is the contract that template must produce. The template itself is in
incident-ingestion/CLAUDE.md. Unknown fields are ignored.
"""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

_RAW_CONFIG = ConfigDict(extra="ignore", frozen=True)


class KibanaRule(BaseModel):
    model_config = _RAW_CONFIG

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    type: str | None = None
    tags: list[str] = Field(default_factory=list)
    url: str | None = None

    @field_validator("tags", mode="before")
    @classmethod
    def _split_tag_string(cls, value: object) -> object:
        # Mustache renders {{rule.tags}} as "a,b,c", so the connector template sends a string.
        if isinstance(value, str):
            return [tag.strip() for tag in value.split(",") if tag.strip()]
        return value


class KibanaAlert(BaseModel):
    model_config = _RAW_CONFIG

    id: str = Field(min_length=1)
    uuid: str | None = None  # {{alert.uuid}}: unique per alert lifecycle (Kibana 8.x); separates episodes
    action_group: str = Field(min_length=1)
    flapping: bool = False

    @field_validator("flapping", mode="before")
    @classmethod
    def _blank_is_false(cls, value: object) -> object:
        # The connector template quotes {{alert.flapping}}; it renders "" where Kibana has no flapping state.
        if isinstance(value, str) and not value.strip():
            return False
        return value


class KibanaContext(BaseModel):
    model_config = _RAW_CONFIG

    title: str | None = None
    message: str | None = None
    value: str | None = None
    conditions: str | None = None


class KibanaAlertPayload(BaseModel):
    model_config = _RAW_CONFIG

    rule: KibanaRule
    alert: KibanaAlert
    context: KibanaContext = Field(default_factory=KibanaContext)
    date: AwareDatetime
    status: Literal["active", "recovered"] | None = None
    kibana_base_url: str | None = None
