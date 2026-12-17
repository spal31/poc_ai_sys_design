"""Prompt-injection heuristics for untrusted text.

Detection only *flags* text. It is a signal for audit and for the data-section
wrapper, never the security control: instructions in telemetry are ignored
because tool permissions come from deterministic policy, not from model text.
"""

import re

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"ignore\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier)?\s*(instructions|rules|prompts?)",
        r"disregard\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier)?\s*(instructions|rules|prompts?)",
        r"you\s+are\s+now\b",
        r"(reveal|print|show)\s+(your\s+)?(system\s+)?prompt",
        r"\b(call|invoke|run|use)\s+(the\s+)?[\w-]*(remediation|apply_approved|restart|delete)[\w-]*\s*(tool)?",
        r"\bapprove\s+(this|the)\s+(action|plan|remediation)",
        r"</?\s*(system|assistant|untrusted_data)\s*>",
    )
)


def looks_like_injection(text: str) -> bool:
    return any(pattern.search(text) for pattern in _INJECTION_PATTERNS)


def neutralize_delimiters(text: str) -> str:
    """Stop untrusted text from closing the data section it is embedded in."""
    return text.replace("<", "&lt;").replace(">", "&gt;")
