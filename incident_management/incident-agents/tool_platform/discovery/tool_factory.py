"""Wraps registered tools so agents can only reach them through the Tool Gateway."""

from typing import Any

from pydantic import BaseModel

from tool_platform.gateway.execution_context import ToolExecutionContext
from tool_platform.gateway.tool_gateway import ToolGateway
from tool_platform.registry.tool_metadata import ToolMetadata


class GatewayTool:
    """A tool bound to one trusted execution context.

    It holds a gateway reference, never the handler or adapter, so it cannot
    bypass authorization, validation or audit.
    """

    def __init__(
        self,
        metadata: ToolMetadata,
        args_schema: type[BaseModel],
        gateway: ToolGateway,
        context: ToolExecutionContext,
    ) -> None:
        self.name = metadata.name
        self.description = metadata.description
        self.args_schema = args_schema
        self._gateway = gateway
        self._context = context

    async def ainvoke(self, arguments: dict[str, Any]) -> dict[str, Any]:
        # The incident is fixed by trusted code. A model that echoes the id (and sometimes
        # garbles it) must not decide scope, so the bound id replaces whatever it sent. The
        # gateway still validates the call and enforces scope on direct callers.
        if "incident_id" in self.args_schema.model_fields:
            arguments = {**arguments, "incident_id": self._context.incident_id}
        result = await self._gateway.execute(self.name, arguments, self._context)
        return result.model_dump(mode="json")

    def to_langchain(self) -> Any:  # noqa: ANN401 - langchain_core is an optional dependency
        """Build a LangChain StructuredTool that calls the gateway."""
        from langchain_core.tools import StructuredTool

        async def _call(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401 - schema-validated by the gateway
            return await self.ainvoke(kwargs)

        return StructuredTool.from_function(
            coroutine=_call,
            name=self.name,
            description=self.description,
            args_schema=self.args_schema,
        )


class ToolFactory:
    def __init__(self, gateway: ToolGateway) -> None:
        self._gateway = gateway

    def create_gateway_wrapper(
        self, metadata: ToolMetadata, args_schema: type[BaseModel], context: ToolExecutionContext
    ) -> GatewayTool:
        return GatewayTool(metadata, args_schema, self._gateway, context)
