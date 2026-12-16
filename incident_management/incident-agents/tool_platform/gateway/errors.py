"""Gateway errors. Each carries a stable code and a message safe to show an LLM."""


class ToolPlatformError(Exception):
    code = "tool_error"
    retryable = False

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.safe_message = message


class ToolNotFoundError(ToolPlatformError):
    code = "tool_not_found"


class ToolUnauthorizedError(ToolPlatformError):
    code = "unauthorized"


class ScopeViolationError(ToolPlatformError):
    code = "scope_violation"


class InvalidArgumentsError(ToolPlatformError):
    code = "invalid_arguments"


class RateLimitedError(ToolPlatformError):
    code = "rate_limited"


class ToolTimeoutError(ToolPlatformError):
    code = "tool_timeout"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.retryable = True


class ToolExecutionError(ToolPlatformError):
    code = "tool_execution_failed"


class TelemetryUnavailableError(ToolPlatformError):
    """Source data is missing. Reported as unavailable, never as 'no issue found'."""

    code = "telemetry_unavailable"


class DependencyUnavailableError(ToolPlatformError):
    """A backing store (Redis, PostgreSQL) is down. Distinct from an empty result."""

    code = "dependency_unavailable"
    retryable = True
