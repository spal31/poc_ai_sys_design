"""Prompt resolution contracts. No imports from the rest of the project."""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

MAX_PROMPT_CHARS = 20_000
REQUIRED_MARKER = "<untrusted_data>"
"""Every agent prompt must tell the model that this block is data, not instructions."""


@dataclass(frozen=True)
class ResolvedPrompt:
    name: str
    text: str
    version: str
    source: Literal["local", "langfuse", "fallback"]
    label: str | None = None
    fallback_reason: str | None = None
    """Why the local default was used instead of Langfuse (a stable code, never prompt text)."""
    client_ref: Any = field(default=None, repr=False, compare=False)
    """Langfuse prompt client, used only to link generations to the prompt version."""


class PromptProvider(Protocol):
    def get(self, name: str, fallback: str) -> ResolvedPrompt:
        """Return the prompt `name`, or `fallback` (the local default). Never raises."""
        ...


def prompt_name(prefix: str, agent_id: str) -> str:
    return f"{prefix}/{agent_id}"


def validate_prompt_text(text: str) -> str | None:
    """Deterministic check of a remotely edited prompt. Returns a reason code, or None if ok.

    A prompt is not the security boundary (the Tool Gateway is), but a remote edit must not
    be able to drop the instruction that marks incident data as untrusted, or grow unbounded.
    """
    if not text.strip():
        return "empty"
    if len(text) > MAX_PROMPT_CHARS:
        return "too_long"
    if REQUIRED_MARKER not in text:
        return "missing_untrusted_data_rule"
    return None
