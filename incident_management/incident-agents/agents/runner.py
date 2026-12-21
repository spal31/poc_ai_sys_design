"""Shared execution contract for every agent run.

context (trusted builder) -> least-privilege tools (gateway-bound) -> bounded model call
(timeout, retry on transient errors only) -> `AgentResult`. Failures become data.
"""

import asyncio
import logging
import random
import uuid
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from datetime import datetime

from pydantic import BaseModel

from agents.prompts import PROMPT_VERSION
from agents.result import AgentResult, FailureCode, failed
from bootstrap import Platform
from context_engine.context_builder import ContextBuildError
from context_engine.rendering import render_context_for_agent
from guardrails import redact_text
from llm import ModelOutputError, ModelTransientError, ReasoningModel
from prompt_management import PromptProvider, ResolvedPrompt, prompt_name
from memory.errors import MemoryUnavailableError
from tool_platform import ToolExecutionContext

logger = logging.getLogger(__name__)

MAX_EXTRA_CHARS = 1500
MAX_LOG_EXCERPT_CHARS = 800


def log_excerpt(text: str) -> str:
    """Model prose for a log line: redacted, one line, capped."""
    one_line = " ".join(redact_text(text).split())
    return one_line if len(one_line) <= MAX_LOG_EXCERPT_CHARS else one_line[:MAX_LOG_EXCERPT_CHARS] + "..."


@dataclass(frozen=True)
class AgentSpec:
    agent_id: str
    system_prompt: str
    tool_categories: Collection[str]
    excluded_tools: Collection[str] = ()


def trusted_context(
    agent_id: str, incident_id: str, environment: str, correlation_id: str, *, approval_id: str | None = None
) -> ToolExecutionContext:
    """Identity and scope are set by application code, never by the model."""
    return ToolExecutionContext(
        agent_id=agent_id,
        incident_id=incident_id,
        environment=environment,
        execution_id=f"{agent_id}-{uuid.uuid4().hex[:12]}",
        correlation_id=correlation_id,
        approval_id=approval_id,
    )


class AgentRunner:
    def __init__(
        self,
        platform: Platform,
        model: ReasoningModel,
        *,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        prompts: PromptProvider | None = None,
    ) -> None:
        self._platform = platform
        self._prompts = prompts or platform.prompts
        self._model = model
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter

    async def run[T: BaseModel](
        self,
        spec: AgentSpec,
        *,
        incident_id: str,
        task: str,
        output_model: type[T],
        extra_instructions: str = "",
        trace_id: str | None = None,
        correlation_id: str | None = None,
    ) -> AgentResult[T]:
        """Run one agent inside an `agent:<id>` span. Tracing only observes the result."""
        trace = trace_id or uuid.uuid4().hex
        with self._platform.tracer.span(
            f"agent:{spec.agent_id}",
            kind="agent",
            input={"task": task, "validator_feedback": extra_instructions},
            metadata={
                "agent_id": spec.agent_id,
                "incident_id": incident_id,
                "correlation_id": correlation_id or trace,
                "output_model": output_model.__name__,
                "tool_categories": sorted(spec.tool_categories),
            },
        ) as span:
            result = await self._run(
                spec,
                incident_id=incident_id,
                task=task,
                output_model=output_model,
                extra_instructions=extra_instructions,
                trace_id=trace,
                correlation_id=correlation_id,
            )
            span.update(
                output=result.output,
                metadata={
                    "status": result.status,
                    "prompt_name": result.prompt_name,
                    "prompt_version": result.prompt_version,
                    "prompt_source": result.prompt_source,
                    "failure_code": result.failure.code.value if result.failure else None,
                    "retryable": result.failure.retryable if result.failure else None,
                    "evidence_count": len(result.evidence_ids),
                    "notes": list(result.notes),
                    "context_profile_version": result.context_profile_version,
                    "duration_ms": int((result.finished_at - result.started_at).total_seconds() * 1000),
                },
                level="ERROR" if result.status == "failed" else None,
                status_message=result.failure.code.value if result.failure else None,
            )
            return result

    async def _resolve_prompt(self, spec: AgentSpec) -> ResolvedPrompt:
        """Langfuse prompt (cached, validated) or the local default. Never raises.

        The SDK call may block on a cache miss, so it runs in a worker thread."""
        name = prompt_name(self._platform.settings.prompt_name_prefix, spec.agent_id)
        try:
            resolved = await asyncio.to_thread(self._prompts.get, name, spec.system_prompt)
        except Exception:  # noqa: BLE001 - a provider bug must not stop the agent
            logger.warning("prompt_provider_failed name=%s", name, exc_info=True)
            resolved = ResolvedPrompt(name, spec.system_prompt, PROMPT_VERSION, "fallback", fallback_reason="provider_error")
        if resolved.source != "langfuse":  # local text is versioned by the repository
            resolved = replace(resolved, version=PROMPT_VERSION)
        return resolved

    async def _run[T: BaseModel](
        self,
        spec: AgentSpec,
        *,
        incident_id: str,
        task: str,
        output_model: type[T],
        extra_instructions: str = "",
        trace_id: str | None = None,
        correlation_id: str | None = None,
    ) -> AgentResult[T]:
        started = self._clock()
        trace = trace_id or uuid.uuid4().hex
        settings = self._platform.settings

        def fail(
            code: FailureCode, retryable: bool, message: str, reason: str | None = None
        ) -> AgentResult[BaseModel]:
            logger.warning(
                "agent_failed agent_id=%s incident_id=%s trace_id=%s code=%s reason=%s",
                spec.agent_id, incident_id, trace, code.value, reason or "-",
            )
            return failed(
                agent_id=spec.agent_id, incident_id=incident_id, trace_id=trace,
                started_at=started, finished_at=self._clock(), code=code,
                retryable=retryable, message=message,
            )

        try:
            metadata = await self._platform.active.get_metadata(incident_id)
            if metadata is None:
                return fail(FailureCode.CONTEXT_UNAVAILABLE, False, "Incident not found.")  # type: ignore[return-value]
            agent_context = await self._platform.context_builder.build_context(
                spec.agent_id, incident_id, task[:300]
            )
        except ContextBuildError as err:
            return fail(FailureCode.CONTEXT_UNAVAILABLE, False, f"Context error: {err.code}.")  # type: ignore[return-value]
        except MemoryUnavailableError:
            return fail(FailureCode.CONTEXT_UNAVAILABLE, True, "Memory store unavailable.")  # type: ignore[return-value]

        resolved = await self._resolve_prompt(spec)
        user_prompt = render_context_for_agent(agent_context)
        if extra_instructions:
            user_prompt += f"\nValidator feedback (trusted):\n{extra_instructions[:MAX_EXTRA_CHARS]}"

        last_error: AgentResult[BaseModel] | None = None
        for attempt in range(settings.max_agent_attempts):
            context = trusted_context(
                spec.agent_id, incident_id, metadata.environment, correlation_id or trace
            )
            execution_id = context.execution_id
            tools = self._platform.discovery.discover(context, spec.tool_categories, exclude=spec.excluded_tools)
            try:
                run = await asyncio.wait_for(
                    self._model.run(
                        system_prompt=resolved.text,
                        user_prompt=user_prompt,
                        tools=tools,
                        output_model=output_model,
                        max_steps=settings.max_agent_steps,
                        prompt_ref=resolved.client_ref,
                    ),
                    timeout=settings.agent_run_timeout_seconds,
                )
            except ModelOutputError as err:
                return fail(FailureCode.INVALID_OUTPUT, False, f"Model output rejected: {err.code}.", err.code)  # type: ignore[return-value]
            except TimeoutError:
                last_error = fail(FailureCode.TIMEOUT, True, "Agent run timed out.")
            except ModelTransientError:
                last_error = fail(FailureCode.MODEL_UNAVAILABLE, True, "Model temporarily unavailable.")
            except Exception as err:  # noqa: BLE001 - boundary: agents return failures, never raise
                # Type only: exception messages can contain payload values or secrets.
                logger.warning("agent_error agent_id=%s type=%s", spec.agent_id, type(err).__name__)
                return fail(FailureCode.MODEL_UNAVAILABLE, False, "Agent run failed unexpectedly.")  # type: ignore[return-value]
            else:
                notes = ("injection_suspected_in_evidence",) if run.injection_suspected else ()
                return AgentResult(
                    agent_id=spec.agent_id,
                    incident_id=incident_id,
                    trace_id=trace,
                    status="success",
                    started_at=started,
                    finished_at=self._clock(),
                    output=run.output,
                    evidence_ids=run.evidence_ids,
                    notes=notes,
                    prompt_name=resolved.name,
                    prompt_version=resolved.version,
                    prompt_source=resolved.source,
                    context_profile_version=agent_context.profile_version,
                )
            finally:
                self._platform.gateway.release(execution_id)
            if attempt + 1 < settings.max_agent_attempts:
                await self._sleep(min(2.0 ** attempt, 8.0) * (0.5 + self._jitter()))
        assert last_error is not None
        return last_error  # type: ignore[return-value]
