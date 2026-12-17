"""Known services and environments, loaded from the simulator topology."""

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict


class ServiceInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    replicas: int
    downstream: tuple[str, ...]
    upstream: tuple[str, ...]
    key_metrics: tuple[str, ...]


class ServiceInventory:
    """Read-only view of the services and environments agents may refer to."""

    def __init__(self, services: Iterable[ServiceInfo], environments: Iterable[str]) -> None:
        self._services = {service.name: service for service in services}
        self._environments = frozenset(environments)

    @classmethod
    def from_topology_file(cls, path: Path, *, environments: Iterable[str]) -> "ServiceInventory":
        document: Mapping[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
        services = [
            ServiceInfo(
                name=name,
                replicas=int(spec.get("replicas", 1)),
                downstream=tuple(edge["service"] for edge in spec.get("downstream") or []),
                upstream=tuple(edge["service"] for edge in spec.get("upstream") or []),
                key_metrics=tuple(spec.get("key_metrics") or ()),
            )
            for name, spec in document["services"].items()
        ]
        return cls(services, environments)

    def has_service(self, name: str) -> bool:
        return name in self._services

    def has_environment(self, name: str) -> bool:
        return name in self._environments

    def service(self, name: str) -> ServiceInfo | None:
        return self._services.get(name)

    def service_names(self) -> frozenset[str]:
        return frozenset(self._services)
