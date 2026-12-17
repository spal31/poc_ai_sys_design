"""Tool metadata contract, validated at startup."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ToolCategory = Literal["metrics", "logs", "traces", "memory", "infrastructure", "remediation"]


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    BLOCKED = "blocked"


class ToolMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_id: str = Field(pattern=r"^[a-z][a-z0-9_]{2,63}$")
    name: str
    description: str = Field(min_length=1, max_length=500)
    category: ToolCategory
    allowed_agents: tuple[str, ...] = Field(min_length=1)
    risk_level: RiskLevel
    read_only: bool
    allowed_environments: tuple[str, ...] = Field(min_length=1)
    timeout_seconds: int = Field(default=10, gt=0, le=120)
    max_results: int = Field(default=100, gt=0, le=1000)
    enabled: bool = True
    version: str = "1.0"

    @property
    def mutates_infrastructure(self) -> bool:
        """True for side-effecting tools that change (simulated) infrastructure state.

        Memory writes (`save_agent_*`) are not read-only but only touch incident memory
        through validated services, so they follow normal authorization.
        """
        return not self.read_only and self.category != "memory"
