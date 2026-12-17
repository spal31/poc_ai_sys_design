"""Memory-layer errors. 'Absent' is a normal result; these signal real problems."""


class MemoryStoreError(Exception):
    """Base class for memory errors."""


class MemoryUnavailableError(MemoryStoreError):
    """A backing store could not be reached. Must never be read as 'no data'."""


class VersionConflictError(MemoryStoreError):
    """Optimistic concurrency check failed."""


class CapacityExceededError(MemoryStoreError):
    """A per-incident bound was reached."""


class FindingRejectedError(MemoryStoreError):
    """A finding failed deterministic validation and was not stored."""

    def __init__(self, issues: tuple[str, ...]) -> None:
        super().__init__("Finding rejected: " + ", ".join(issues))
        self.issues = issues


class ConsolidationRefusedError(MemoryStoreError):
    """Consolidation preconditions were not met."""
