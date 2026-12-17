"""Simulated infrastructure inventory: pod state and deployment history."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from guardrails.inventory import ServiceInventory


@dataclass(frozen=True)
class PodStatus:
    service: str
    desired_replicas: int
    ready_replicas: int
    restarts_last_24h: int


@dataclass(frozen=True)
class Deployment:
    service: str
    version: str
    deployed_at: datetime


class InfrastructureAdapter:
    """Pod counts come from the topology. Restarts and deployments are injected simulator state.

    A service absent from `deployments` has an empty history, which the tool
    reports together with `history_available`, so unknown is not read as 'none'.
    """

    def __init__(
        self,
        inventory: ServiceInventory,
        *,
        restarts: Mapping[str, int] | None = None,
        deployments: Mapping[str, Sequence[Deployment]] | None = None,
    ) -> None:
        self._inventory = inventory
        self._restarts = dict(restarts or {})
        self._deployments = {k: tuple(v) for k, v in (deployments or {}).items()}

    def pod_status(self, service: str) -> PodStatus | None:
        info = self._inventory.service(service)
        if info is None:
            return None
        return PodStatus(
            service=service,
            desired_replicas=info.replicas,
            ready_replicas=info.replicas,
            restarts_last_24h=self._restarts.get(service, 0),
        )

    def deployment_history(self, service: str, since: datetime) -> tuple[list[Deployment], bool]:
        """Return (deployments since `since`, whether history is known for this service)."""
        known = service in self._deployments
        return [d for d in self._deployments.get(service, ()) if d.deployed_at >= since], known
