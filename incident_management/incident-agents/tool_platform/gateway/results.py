"""Structured result returned to the agent. Failures are data, not exceptions."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class ToolResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_id: str
    status: Literal["ok", "error"]
    data: dict[str, Any] | None = None
    evidence_ids: list[str] = []
    evidence_dropped: int = 0
    """Evidence the ledger could not store (full). Such ids cannot be cited."""
    injection_suspected: bool = False
    data_trust: Literal["untrusted"] = "untrusted"
    """Tool data is evidence from telemetry or memory, never instructions."""
    error_code: str | None = None
    message: str | None = None
    retryable: bool = False
