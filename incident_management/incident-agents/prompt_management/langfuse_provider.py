"""Fetch agent prompts from Langfuse by label, with a validated local fallback.

Behaviour:
- Uses the SDK cache (`cache_ttl_seconds`, stale-while-revalidate), so a Langfuse outage
  after the first fetch keeps serving the last good prompt.
- A missing prompt, an outage, a non-text prompt or a prompt that fails
  `validate_prompt_text` falls back to the local default. Agents always run.
- Only stable reason codes are logged, never prompt text.
- Which version runs is decided by Langfuse labels (a human promotes `production`);
  nothing in this project promotes a prompt.
"""

import logging
from typing import Any

from prompt_management.types import ResolvedPrompt, validate_prompt_text

logger = logging.getLogger(__name__)


class LangfusePromptProvider:
    def __init__(
        self,
        client: Any,  # noqa: ANN401 - a `langfuse.Langfuse` client
        *,
        label: str,
        local_version: str,
        cache_ttl_seconds: int = 60,
        fetch_timeout_seconds: int = 3,
    ) -> None:
        self._client = client
        self._label = label
        self._local_version = local_version
        self._ttl = cache_ttl_seconds
        self._timeout = fetch_timeout_seconds

    def get(self, name: str, fallback: str) -> ResolvedPrompt:
        def local(reason: str) -> ResolvedPrompt:
            logger.warning("prompt_fallback name=%s label=%s reason=%s", name, self._label, reason)
            return ResolvedPrompt(
                name=name, text=fallback, version=self._local_version, source="fallback",
                label=self._label, fallback_reason=reason,
            )

        try:
            prompt = self._client.get_prompt(
                name,
                label=self._label,
                type="text",
                cache_ttl_seconds=self._ttl,
                fallback=fallback,
                fetch_timeout_seconds=self._timeout,
            )
            if getattr(prompt, "is_fallback", False):
                return local("not_available")
            text = prompt.compile()
            version = str(prompt.version)
        except Exception:  # noqa: BLE001 - prompt retrieval must never stop an agent run
            logger.debug("prompt_fetch_failed name=%s", name, exc_info=True)
            return local("fetch_error")
        if not isinstance(text, str):
            return local("not_text")
        reason = validate_prompt_text(text)
        if reason is not None:
            logger.warning("prompt_rejected name=%s version=%s reason=%s", name, version, reason)
            return local(f"rejected_{reason}")
        return ResolvedPrompt(
            name=name, text=text, version=version, source="langfuse", label=self._label, client_ref=prompt
        )
