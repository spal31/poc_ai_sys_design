"""Single place that reads environment variables for incident-agents."""

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

_DEFAULT_SIMULATOR_ROOT = Path(__file__).resolve().parent.parent / "incident-simulator"


class PlatformSettings(BaseModel):
    """Validated settings. Defaults are safe local-POC values."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    environment: str = "simulator"
    simulator_root: Path = _DEFAULT_SIMULATOR_ROOT
    max_tool_calls_per_execution: int = Field(default=50, gt=0, le=500)
    max_tool_output_chars: int = Field(default=20_000, gt=0, le=200_000)
    max_incident_payload_bytes: int = Field(default=65_536, gt=0)
    max_investigation_window_hours: int = Field(default=24, gt=0, le=168)
    active_incident_ttl_seconds: int = Field(default=7 * 24 * 3600, gt=0)
    agent_scratchpad_ttl_seconds: int = Field(default=3600, gt=0)
    approval_ttl_seconds: int = Field(default=1800, gt=0)
    dependency_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    model_window_tokens: int = Field(default=32_000, gt=1000, le=2_000_000)
    instruction_reserve_tokens: int = Field(default=2_000, ge=0)
    output_reserve_tokens: int = Field(default=4_000, ge=0)

    @classmethod
    def from_env(cls) -> "PlatformSettings":
        """Read AGENTS_* variables. Unset variables keep their defaults."""
        raw: dict[str, object] = {}
        for name in cls.model_fields:
            value = os.environ.get(f"AGENTS_{name.upper()}")
            if value is not None:
                raw[name] = value
        return cls.model_validate(raw)
