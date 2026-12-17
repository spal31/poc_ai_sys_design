"""Trusted startup registration of every approved tool."""

from tool_platform.registry.registration import validate_registry
from tool_platform.registry.tool_registry import ToolRegistry
from tool_platform.tools.deps import ToolDeps
from tool_platform.tools.infrastructure_tools import register_infrastructure_tools
from tool_platform.tools.logs_tools import register_logs_tools
from tool_platform.tools.memory_tools import register_memory_tools
from tool_platform.tools.metrics_tools import register_metrics_tools
from tool_platform.tools.remediation_tools import register_remediation_tools


def build_registry(deps: ToolDeps) -> ToolRegistry:
    """Register approved tool modules, validate, freeze. Nothing loads plugins by name."""
    registry = ToolRegistry()
    register_metrics_tools(registry, deps)
    register_logs_tools(registry, deps)
    register_infrastructure_tools(registry, deps)
    register_memory_tools(registry, deps)
    register_remediation_tools(registry, deps)
    validate_registry(registry)
    return registry
