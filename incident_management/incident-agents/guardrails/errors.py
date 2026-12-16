"""Guardrail violations. Messages carry rule codes and field names, never payload values."""


class GuardrailViolation(Exception):
    """A deterministic policy check rejected a request or output."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.safe_message = message


class InputRejected(GuardrailViolation):
    """An incident payload failed input validation."""


class QueryRejected(GuardrailViolation):
    """Tool arguments exceeded query or resource limits."""


class OutputRejected(GuardrailViolation):
    """A tool result or agent output failed validation."""


class ActionRejected(GuardrailViolation):
    """A remediation action is blocked or its approval is invalid."""
