"""LangChain-backed `ReasoningModel`: a bounded tool loop that ends in a structured answer.

The structured output is delivered as a final "answer" tool call whose arguments are
validated by the Pydantic output model. Every other tool call is executed through the
`GatewayTool`, i.e. the Tool Gateway, never directly.
"""

import json
import logging
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, ValidationError

from guardrails.injection import neutralize_delimiters
from llm.protocol import ModelOutputError, ModelRun, ModelTransientError, T, ToolLike
from observability import NOOP_TRACER, Tracer

logger = logging.getLogger(__name__)

ANSWER_TOOL = "submit_final_answer"
MAX_FORMAT_NUDGES = 2
MAX_ANSWER_REPAIRS = 2
MAX_FEEDBACK_ERRORS = 5
_FORMAT_REMINDER = (
    "Your last reply contained no tool call, so it was discarded. Reply only by calling a tool. "
    f"When you have enough evidence, call {ANSWER_TOOL} with your structured answer."
)

def _validation_feedback(err: ValidationError) -> str:
    """Rule violations of a rejected answer: field paths and messages only, no submitted values."""
    problems = [
        f"{'.'.join(str(part) for part in e['loc'])}: {e['msg']}"
        for e in err.errors(include_url=False, include_context=False, include_input=False)[:MAX_FEEDBACK_ERRORS]
    ]
    return (
        f"{ANSWER_TOOL} was rejected: " + "; ".join(problems) + f". Call {ANSWER_TOOL} again with a corrected answer. "
        "Every finding needs at least one evidence id that a tool result returned. "
        "If no tool returned evidence, lower your confidence and cite what was returned."
    )


_TRANSIENT_STATUS = frozenset({408, 409, 429})
_TRANSIENT_NAMES = frozenset({
    "RateLimitError", "APITimeoutError", "APIConnectionError", "InternalServerError",
    "ServiceUnavailableError", "OverloadedError", "ConnectError", "ConnectTimeout", "ReadTimeout",
    "ReadError", "RemoteProtocolError",
})


def is_transient_provider_error(err: BaseException) -> bool:
    """Retryable provider failures: timeouts, connection errors, 408/409/429 and 5xx.

    Matched by HTTP status or class name so no provider SDK has to be imported here."""
    if isinstance(err, (TimeoutError, ConnectionError)):
        return True
    status = getattr(err, "status_code", None) or getattr(getattr(err, "response", None), "status_code", None)
    if isinstance(status, int):
        return status in _TRANSIENT_STATUS or status >= 500
    return type(err).__name__ in _TRANSIENT_NAMES


_NO_TEMPERATURE_PREFIXES = ("gpt-5", "o1", "o3", "o4")


def _accepts_temperature(model: str) -> bool:
    """GPT-5 and o-series reasoning models reject a `temperature` parameter."""
    name = model.split(":", 1)[-1].lower()
    return not name.startswith(_NO_TEMPERATURE_PREFIXES)


def build_chat_model(model: str | None) -> Any:  # noqa: ANN401 - provider-specific type
    """Create a chat model from `provider:model`. Provider SDKs read their own API keys."""
    if not model:
        raise ModelOutputError("llm_not_configured")
    from langchain.chat_models import init_chat_model

    if _accepts_temperature(model):
        return init_chat_model(model, temperature=0)
    return init_chat_model(model)


class LangChainReasoningModel:
    def __init__(self, chat_model: Any, tracer: Tracer = NOOP_TRACER) -> None:  # noqa: ANN401
        self._chat_model = chat_model
        self._tracer = tracer
        self._model_name = str(
            getattr(chat_model, "model_name", None) or getattr(chat_model, "model", None) or "unknown"
        )

    async def run(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        tools: Sequence[ToolLike],
        output_model: type[T],
        max_steps: int,
        prompt_ref: Any = None,  # noqa: ANN401
    ) -> ModelRun[T]:
        from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
        from langchain_core.tools import StructuredTool

        by_name = {tool.name: tool for tool in tools}
        answer_tool = StructuredTool.from_function(
            func=lambda **_: "",
            name=ANSWER_TOOL,
            description="Submit the final structured answer. Call exactly once when done.",
            args_schema=output_model,
        )
        all_tools = [*(t.to_langchain() for t in tools), answer_tool]
        bound = self._chat_model.bind_tools(all_tools)
        forced: Any = None  # bound lazily: the provider must be forced to call the answer tool
        messages: list[Any] = [SystemMessage(system_prompt), HumanMessage(user_prompt)]
        evidence: set[str] = set()
        calls = 0
        nudges = 0
        repairs = 0
        injection = False

        for step in range(1, max_steps + 1):
            # The last step, and any step after a prose reply, must be the answer: a model that
            # keeps calling tools or writing prose would otherwise end with no answer at all.
            if step == max_steps or nudges > 0 or repairs > 0:
                if forced is None:
                    forced = self._chat_model.bind_tools(all_tools, tool_choice=ANSWER_TOOL)
                reply = await self._generate(forced, messages, step, prompt_ref)
            else:
                reply = await self._generate(bound, messages, step, prompt_ref)
            messages.append(reply)
            tool_calls = list(getattr(reply, "tool_calls", None) or [])
            if not tool_calls:
                # Models sometimes end with prose. Remind them of the contract a bounded
                # number of times; the reply is never used as an answer.
                nudges += 1
                if nudges > MAX_FORMAT_NUDGES:
                    raise ModelOutputError("no_structured_answer")
                messages.append(HumanMessage(_FORMAT_REMINDER))
                continue
            for call in tool_calls:
                if call["name"] == ANSWER_TOOL:
                    try:
                        output = output_model.model_validate(call["args"])
                    except ValidationError as err:
                        # Give the model the validation errors (paths and rules only, never
                        # the submitted values) and let it correct the answer, a bounded number of times.
                        repairs += 1
                        if repairs > MAX_ANSWER_REPAIRS:
                            raise ModelOutputError("invalid_structured_output") from err
                        messages.append(ToolMessage(content=_validation_feedback(err), tool_call_id=call["id"]))
                        continue
                    return ModelRun(
                        output=output,
                        evidence_ids=frozenset(evidence),
                        tool_calls=calls,
                        injection_suspected=injection,
                    )
                tool = by_name.get(call["name"])
                if tool is None:  # not discovered for this agent: never executed
                    content = json.dumps({"status": "error", "error_code": "tool_not_found"})
                else:
                    calls += 1
                    result = await tool.ainvoke(dict(call["args"]))
                    evidence.update(result.get("evidence_ids") or [])
                    injection = injection or bool(result.get("injection_suspected"))
                    # Tool results are telemetry: delimited and escaped like the initial context.
                    content = (
                        "<untrusted_data>\n"
                        + neutralize_delimiters(json.dumps(result, default=str))
                        + "\n</untrusted_data>"
                    )
                messages.append(ToolMessage(content=content, tool_call_id=call["id"]))
        raise ModelOutputError("step_limit_exceeded")

    async def _generate(
        self, bound: Any, messages: list[Any], step: int, prompt_ref: Any  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        """One model call inside a `generation` span (model, token usage, tool names)."""
        prompt = (
            [{"role": getattr(m, "type", "?"), "content": getattr(m, "content", "")} for m in messages]
            if self._tracer.capture_content
            else None
        )
        with self._tracer.span(
            "llm_call",
            kind="generation",
            input=prompt,
            metadata={"step": step, "message_count": len(messages)},
            prompt=prompt_ref,  # links the generation to its Langfuse prompt version
        ) as span:
            try:
                reply = await bound.ainvoke(messages)
            except Exception as err:  # noqa: BLE001 - provider SDK errors are classified, never leaked
                transient = is_transient_provider_error(err)
                span.update(metadata={"provider_error": type(err).__name__, "transient": transient}, level="ERROR")
                # Type only: provider messages can embed request fragments or keys.
                logger.warning("llm_provider_error type=%s transient=%s step=%d", type(err).__name__, transient, step)
                # `from None`: provider messages can embed request fragments or keys.
                if transient:
                    raise ModelTransientError(type(err).__name__) from None
                raise ModelOutputError("provider_error") from None
            usage = getattr(reply, "usage_metadata", None) or {}
            calls = list(getattr(reply, "tool_calls", None) or [])
            span.update(
                model=self._model_name,
                usage={k: int(usage[k]) for k in ("input_tokens", "output_tokens") if k in usage} or None,
                metadata={"tool_calls": [c["name"] for c in calls]},
                output=[{"name": c["name"], "args": c["args"]} for c in calls] or None,
            )
            return reply


__all__ = ["ANSWER_TOOL", "LangChainReasoningModel", "build_chat_model"]
