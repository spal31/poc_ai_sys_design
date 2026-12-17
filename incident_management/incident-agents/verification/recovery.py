"""Recovery verification against simulator state. SIMULATION: a projection, not a live probe.

The simulator's telemetry is a fixed fixture, so post-action recovery is projected:
peak concurrent connections served during the incident (`db_active_connections`) divided
by the pool size now in simulator state. Queued requests (`db_pool_pending_requests`) are
deliberately not counted as steady demand; this is a simplification, not a capacity model. Actions with no recovery model fail closed (not recovered).
"""

from dataclasses import dataclass, field

from bootstrap import Platform
from contracts.actions import ActionType, RemediationProposal
from memory.errors import MemoryUnavailableError
from tool_platform.gateway.errors import TelemetryUnavailableError


@dataclass(frozen=True)
class RecoveryResult:
    recovered: bool
    checks: dict[str, bool] = field(default_factory=dict)
    detail: str = ""
    projected_pool_utilization_percent: float | None = None


class RecoveryVerifier:
    def __init__(self, platform: Platform) -> None:
        self._platform = platform

    async def verify(self, proposal: RemediationProposal) -> RecoveryResult:
        state = self._platform.remediation.state(proposal.target)
        applied = all(state.get(k) == int(v) for k, v in proposal.parameters.items())
        checks = {"action_reflected_in_state": applied}
        pool_max = state.get("pool_max_connections")
        if proposal.action_type != ActionType.UPDATE_CONFIG or not pool_max:
            checks["recovery_model_available"] = False
            return RecoveryResult(False, checks, "No recovery model for this action; escalate.")
        try:
            demand = await self._peak_demand(proposal)
        except TelemetryUnavailableError:
            checks["telemetry_available"] = False
            return RecoveryResult(False, checks, "Telemetry unavailable; cannot verify recovery.")
        except MemoryUnavailableError:
            checks["memory_available"] = False
            return RecoveryResult(False, checks, "Memory unavailable; cannot verify recovery.")
        utilization = round(100.0 * demand / pool_max, 1)
        limit = self._platform.settings.recovery_max_pool_utilization_percent
        checks["pool_utilization_within_threshold"] = utilization <= limit
        recovered = all(checks.values())
        return RecoveryResult(
            recovered,
            checks,
            f"Projected pool utilization {utilization}% (limit {limit}%).",
            utilization,
        )

    async def _peak_demand(self, proposal: RemediationProposal) -> float:
        stats = await self._platform.metrics.stats(
            proposal.incident_id,
            metric="db_active_connections",
            service=proposal.target,
            window_minutes=120,
            max_points=1,
        )
        return stats.maximum
