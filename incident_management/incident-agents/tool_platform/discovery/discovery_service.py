"""Least-privilege tool discovery. Convenience only: the gateway re-authorizes every call."""

from collections.abc import Collection

from tool_platform.discovery.tool_factory import GatewayTool, ToolFactory
from tool_platform.gateway.execution_context import ToolExecutionContext
from tool_platform.gateway.policy_engine import ToolPolicyEngine
from tool_platform.registry.tool_registry import ToolRegistry


class ToolDiscoveryService:
    def __init__(
        self, registry: ToolRegistry, policy: ToolPolicyEngine, factory: ToolFactory
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._factory = factory

    def discover(
        self,
        context: ToolExecutionContext,
        categories: Collection[str],
        *,
        exclude: Collection[str] = (),
    ) -> list[GatewayTool]:
        """Agent identity and environment come from the trusted context, not the caller.

        `exclude` only narrows the offer (a tool the runner performs itself); policy still decides access."""
        return [
            self._factory.create_gateway_wrapper(tool.metadata, tool.input_model, context)
            for tool in self._registry.list_tools()
            if tool.metadata.category in categories
            and tool.metadata.name not in exclude
            and self._policy.can_discover(context.agent_id, context.environment, tool.metadata)
        ]
