"""The mandatory execution boundary for every tool call."""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from contracts.actions import RemediationProposal, compute_plan_hash
from guardrails.errors import GuardrailViolation
from guardrails.output_guardrail import ToolOutputGuardrail
from guardrails.query_guardrail import QueryGuardrail
from memory.protocols import EvidenceStore
from tool_platform.gateway.action_gate import ActionGate
from tool_platform.gateway.audit_service import AuditEvent, AuditService
from tool_platform.gateway.errors import (
    InvalidArgumentsError,
    RateLimitedError,
    ScopeViolationError,
    ToolNotFoundError,
    ToolPlatformError,
    ToolTimeoutError,
)
from tool_platform.gateway.execution_context import ToolExecutionContext
from tool_platform.gateway.policy_engine import ToolPolicyEngine
from tool_platform.gateway.results import ToolResult
from tool_platform.registry.tool_registry import RegisteredTool, ToolRegistry

logger = logging.getLogger(__name__)

Authorization = Literal["allowed", "denied", "not_evaluated"]

_MS_PER_SECOND = 1000
MAX_AUDIT_NAME_CHARS = 64
MAX_AUDIT_ARGUMENT_NAMES = 20
MAX_TRACKED_EXECUTIONS = 10_000
_SCOPED_FIELDS = {"incident_id": "incident_id", "environment": "environment"}


def _audit_names(arguments: Mapping[str, Any]) -> tuple[str, ...]:
    """Argument names are model-controlled, so bound their count and length."""
    names = sorted(str(name)[:MAX_AUDIT_NAME_CHARS] for name in arguments)
    return tuple(names[:MAX_AUDIT_ARGUMENT_NAMES])


class ToolGateway:
    def __init__(
        self,
        *,
        registry: ToolRegistry,
        policy: ToolPolicyEngine,
        query_guardrail: QueryGuardrail,
        output_guardrail: ToolOutputGuardrail,
        action_gate: ActionGate,
        audit: AuditService,
        evidence: EvidenceStore,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float],
        max_calls_per_execution: int,
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._query = query_guardrail
        self._output = output_guardrail
        self._action_gate = action_gate
        self._audit = audit
        self._evidence = evidence
        self._clock = clock
        self._monotonic = monotonic
        self._max_calls = max_calls_per_execution
        self._calls: OrderedDict[str, int] = OrderedDict()

    async def execute(
        self, tool_id: str, arguments: Mapping[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        """Run one tool call. Expected failures come back as a structured error result."""
        started = self._monotonic()
        entry = self._registry.get(tool_id)
        authorization: Authorization = "not_evaluated"
        try:
            self._count_call(context)  # before lookup: unknown-tool floods also spend the budget
            if entry is None:
                raise ToolNotFoundError("Unknown tool.")
            authorization = "denied"  # stays denied unless authorize() returns
            self._policy.authorize(entry.metadata, context)
            authorization = "allowed"
            args = self._bind_and_validate(entry, arguments, context)
            self._query.validate(
                category=entry.metadata.category,
                max_results=entry.metadata.max_results,
                arguments=args.model_dump(),
            )
            if entry.metadata.mutates_infrastructure:
                self._action_gate.check(args, context)
                # Fail closed: a side effect is never started without an audit record of the attempt.
                await self._audit_attempt(entry, tool_id, arguments, context, args)
            async with asyncio.timeout(entry.metadata.timeout_seconds):
                raw = await entry.handler(args, context)
            sanitized = self._output.validate_and_sanitize(
                result=raw, output_model=entry.output_model, incident_id=context.incident_id
            )
            recorded = [e.evidence_id for e in sanitized.evidence if await self._evidence.record(e)]
            result = ToolResult(
                tool_id=tool_id,
                status="ok",
                data=sanitized.data,
                evidence_ids=recorded,
                evidence_dropped=len(sanitized.evidence) - len(recorded),
                injection_suspected=sanitized.injection_suspected,
            )
        except TimeoutError:
            timeout_error = ToolTimeoutError("Tool timed out.")
            if entry is not None and entry.metadata.mutates_infrastructure:
                timeout_error.retryable = False  # outcome unknown; a blind retry could double-apply
            result = self._error(tool_id, timeout_error)
        except ToolPlatformError as err:
            result = self._error(tool_id, err)
        except GuardrailViolation as err:
            result = ToolResult(
                tool_id=tool_id, status="error", error_code=err.code, message=err.safe_message
            )
        except Exception as err:  # noqa: BLE001 - intentional boundary: log, classify, never leak
            # Type only: exception messages can embed telemetry or secrets.
            logger.error(
                "tool_failed error_type=%s tool_id=%s incident_id=%s agent_id=%s correlation_id=%s",
                type(err).__name__,
                tool_id[:MAX_AUDIT_NAME_CHARS],
                context.incident_id,
                context.agent_id,
                context.correlation_id,
            )
            result = ToolResult(
                tool_id=tool_id,
                status="error",
                error_code="tool_execution_failed",
                message="Tool execution failed.",
            )
        try:
            await self._audit_call(entry, tool_id, arguments, context, result, authorization, started)
        except Exception:  # noqa: BLE001 - boundary: the tool already ran, so report its result
            logger.exception("audit_failed tool_id=%s correlation_id=%s", tool_id, context.correlation_id)
        return result

    async def _audit_attempt(
        self,
        entry: RegisteredTool,
        tool_id: str,
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
        args: BaseModel,
    ) -> None:
        await self._audit.record(
            AuditEvent(
                at=self._clock(),
                tool_id=tool_id[:MAX_AUDIT_NAME_CHARS],
                tool_version=entry.metadata.version,
                agent_id=context.agent_id,
                incident_id=context.incident_id,
                execution_id=context.execution_id,
                correlation_id=context.correlation_id,
                authorization="allowed",
                outcome="attempted",
                error_code=None,
                duration_ms=0,
                result_chars=0,
                argument_names=_audit_names(arguments),
                injection_suspected=False,
                approval_id=context.approval_id,
                plan_hash=compute_plan_hash(RemediationProposal.model_validate(args.model_dump())),
            )
        )

    def release(self, execution_id: str) -> None:
        """Forget an execution's call count once the agent run has ended."""
        self._calls.pop(execution_id, None)

    def _count_call(self, context: ToolExecutionContext) -> None:
        count = self._calls.pop(context.execution_id, 0) + 1
        self._calls[context.execution_id] = count  # re-insert: most recently used last
        while len(self._calls) > MAX_TRACKED_EXECUTIONS:
            self._calls.popitem(last=False)
        if count > self._max_calls:
            raise RateLimitedError("Tool call budget for this run is exhausted.")

    @staticmethod
    def _bind_and_validate(
        entry: RegisteredTool, arguments: Mapping[str, Any], context: ToolExecutionContext
    ) -> BaseModel:
        bound = dict(arguments)
        for field, context_attr in _SCOPED_FIELDS.items():
            if field not in entry.input_model.model_fields:
                continue
            trusted = getattr(context, context_attr)
            if bound.get(field, trusted) != trusted:
                raise ScopeViolationError("Request is outside the incident scope.")
            bound[field] = trusted
        try:
            return entry.input_model.model_validate(bound)
        except ValidationError as err:
            fields = sorted({".".join(str(p) for p in e["loc"]) or "<root>" for e in err.errors()})
            raise InvalidArgumentsError(f"Invalid arguments: {', '.join(fields)}.") from err

    @staticmethod
    def _error(tool_id: str, err: ToolPlatformError) -> ToolResult:
        return ToolResult(
            tool_id=tool_id,
            status="error",
            error_code=err.code,
            message=err.safe_message,
            retryable=err.retryable,
        )

    async def _audit_call(
        self,
        entry: RegisteredTool | None,
        tool_id: str,
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
        result: ToolResult,
        authorization: Authorization,
        started: float,
    ) -> None:
        await self._audit.record(
            AuditEvent(
                at=self._clock(),
                tool_id=tool_id[:MAX_AUDIT_NAME_CHARS],
                tool_version=None if entry is None else entry.metadata.version,
                agent_id=context.agent_id,
                incident_id=context.incident_id,
                execution_id=context.execution_id,
                correlation_id=context.correlation_id,
                authorization=authorization,
                outcome="success" if result.status == "ok" else "error",
                error_code=result.error_code,
                duration_ms=int((self._monotonic() - started) * _MS_PER_SECOND),
                result_chars=0 if result.data is None else len(str(result.data)),
                argument_names=_audit_names(arguments),
                injection_suspected=result.injection_suspected,
            )
        )
