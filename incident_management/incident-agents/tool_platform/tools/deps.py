"""Collaborators injected into tool handlers. Handlers never build their own clients."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from guardrails.action_policy import ActionPolicyEngine
from guardrails.inventory import ServiceInventory
from memory.protocols import EvidenceStore
from tool_platform.adapters.infrastructure_adapter import InfrastructureAdapter
from tool_platform.adapters.logs_adapter import LogsAdapter
from tool_platform.adapters.memory_adapter import MemoryAdapter
from tool_platform.adapters.metrics_adapter import MetricsAdapter
from tool_platform.adapters.remediation_adapter import RemediationAdapter


@dataclass(frozen=True)
class ToolDeps:
    inventory: ServiceInventory
    metrics: MetricsAdapter
    logs: LogsAdapter
    infrastructure: InfrastructureAdapter
    memory: MemoryAdapter
    remediation: RemediationAdapter
    action_policy: ActionPolicyEngine
    evidence: EvidenceStore
    clock: Callable[[], datetime]
    environments: tuple[str, ...] = ("simulator",)
    max_output_chars: int = 20_000  # the gateway's output cap; tools that can truncate stay under it
