"""Deterministic tool authorization. The LLM is never an authorization authority."""

from tool_platform.gateway.errors import ScopeViolationError, ToolUnauthorizedError
from tool_platform.gateway.execution_context import ToolExecutionContext
from tool_platform.registry.tool_metadata import RiskLevel, ToolMetadata


class ToolPolicyEngine:
    def can_discover(self, agent_id: str, environment: str, metadata: ToolMetadata) -> bool:
        return (
            metadata.enabled
            and metadata.risk_level is not RiskLevel.BLOCKED
            and agent_id in metadata.allowed_agents
            and environment in metadata.allowed_environments
        )

    def authorize(self, metadata: ToolMetadata, context: ToolExecutionContext) -> None:
        """Repeated at execution time: visibility is not authorization."""
        if not self.can_discover(context.agent_id, context.environment, metadata):
            # One generic message so a caller cannot probe which check failed.
            raise ToolUnauthorizedError("Tool is not available to this agent.")
        if metadata.mutates_infrastructure and context.approval_id is None:
            raise ToolUnauthorizedError("Side-effecting tools require an approval.")
        if not context.incident_id:
            raise ScopeViolationError("No incident scope.")
