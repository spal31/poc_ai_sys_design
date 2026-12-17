"""Generic query and resource limits applied to validated tool arguments.

Tool-specific allowlists (metric names, log fields) live in each tool's input
model. This layer enforces limits that apply to every tool.
"""

import re
from collections.abc import Mapping
from typing import Any

from guardrails.errors import QueryRejected

MAX_STRING_ARG_CHARS = 256
# Only tools that build queries get string pattern checks. Free-text prose fields (findings,
# rollback plans) are bounded by their Pydantic models; a fragment filter would reject valid text.
QUERY_CATEGORIES = frozenset({"metrics", "logs", "traces", "infrastructure"})
_TIME_WINDOW_ARG = "time_window_minutes"
_LIMIT_ARG = "limit"

# Arbitrary shell, SQL or query-language fragments are never valid tool arguments.
_FORBIDDEN_FRAGMENTS = re.compile(
    r"(;|\|\||&&|\$\(|`|--|/\*|\b(drop|delete|insert|update|alter|truncate)\s+\w+|\bunion\s+select\b"
    r"|\bselect\b.+\bfrom\b|\.\./)",
    re.IGNORECASE,
)


class QueryGuardrail:
    def __init__(self, *, max_window_minutes_by_category: Mapping[str, int]) -> None:
        self._max_window = dict(max_window_minutes_by_category)

    def validate(self, *, category: str, max_results: int, arguments: Mapping[str, Any]) -> None:
        window = arguments.get(_TIME_WINDOW_ARG)
        if window is not None:
            limit = self._max_window.get(category)
            if limit is None or window > limit:
                raise QueryRejected("time_window_exceeded", "Requested time window is too large.")
        requested = arguments.get(_LIMIT_ARG)
        if requested is not None and requested > max_results:
            raise QueryRejected("result_limit_exceeded", "Requested result limit is too large.")
        if category not in QUERY_CATEGORIES:
            return
        for name, value in arguments.items():
            if isinstance(value, str):
                self._check_string(name, value)

    @staticmethod
    def _check_string(name: str, value: str) -> None:
        if len(value) > MAX_STRING_ARG_CHARS:
            raise QueryRejected("argument_too_long", f"Argument '{name}' is too long.")
        if _FORBIDDEN_FRAGMENTS.search(value):
            raise QueryRejected("forbidden_pattern", f"Argument '{name}' contains a forbidden pattern.")
