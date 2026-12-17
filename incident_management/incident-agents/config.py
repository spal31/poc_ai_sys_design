"""Single place that reads environment variables for incident-agents."""

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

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
    kafka_bootstrap_servers: str = Field(default="localhost:9092", min_length=1)
    signals_topic: str = Field(default="incident.signals", min_length=1)
    consumer_group: str = Field(default="incident-agents", min_length=1)
    llm_model: str | None = None
    """`provider:model` for langchain `init_chat_model`. API keys are read by the provider SDK."""
    agent_run_timeout_seconds: float = Field(default=120.0, gt=0, le=900)
    max_agent_steps: int = Field(default=8, gt=0, le=30)
    max_agent_attempts: int = Field(default=2, gt=0, le=5)
    max_investigation_rounds: int = Field(default=2, gt=0, le=5)
    max_remedy_attempts: int = Field(default=2, gt=0, le=5)
    approval_wait_seconds: int = Field(default=86_400, gt=0, le=604_800)
    """How long a pending approval may wait before a late decision is refused."""
    recovery_max_pool_utilization_percent: float = Field(default=70.0, gt=0, le=100)
    tracing_enabled: bool = False
    """Langfuse tracing. Credentials come from the SDK's own `LANGFUSE_*` variables."""
    tracing_capture_content: bool = False
    """Send prompts, model replies and agent output (redacted) to Langfuse. Off: ids and statuses only."""
    tracing_environment: str | None = None
    prompt_source: Literal["local", "langfuse"] = "local"
    """`langfuse` fetches agent prompts from Langfuse by label and falls back to the local defaults."""
    prompt_label: str = Field(default="production", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    """Any label except `latest`: that would serve unreviewed versions."""
    prompt_cache_ttl_seconds: int = Field(default=60, ge=0, le=86_400)
    prompt_fetch_timeout_seconds: int = Field(default=3, gt=0, le=30)
    prompt_name_prefix: str = Field(default="incident-agents", min_length=1, max_length=64)

    @field_validator("prompt_label")
    @classmethod
    def _label_is_not_latest(cls, value: str) -> str:
        if value.casefold() == "latest":
            raise ValueError("prompt_label must not be `latest`: it serves unreviewed versions")
        return value

    @classmethod
    def from_env(cls) -> "PlatformSettings":
        """Read AGENTS_* variables. Unset variables keep their defaults."""
        raw: dict[str, object] = {}
        for name in cls.model_fields:
            value = os.environ.get(f"AGENTS_{name.upper()}")
            if value is not None:
                raw[name] = value
        return cls.model_validate(raw)
