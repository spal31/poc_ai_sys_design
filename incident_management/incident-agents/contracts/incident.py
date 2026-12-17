"""Incident metadata contract stored in active memory."""

from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from contracts.ids import Identifier


class IncidentStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class IncidentMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    incident_id: Identifier
    service: Identifier
    severity: Literal["P1", "P2", "P3", "P4"]
    environment: Identifier
    started_at: AwareDatetime
    window_start: AwareDatetime
    window_end: AwareDatetime
    status: IncidentStatus = IncidentStatus.OPEN
    summary: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def _window_is_ordered(self) -> "IncidentMetadata":
        if self.window_end <= self.window_start:
            raise ValueError("window_end must be after window_start")
        return self
