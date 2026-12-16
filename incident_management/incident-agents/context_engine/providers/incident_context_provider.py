"""Loads incident metadata and topology scope for a context."""

from typing import Any

from contracts.incident import IncidentMetadata
from guardrails.inventory import ServiceInventory


class IncidentContextProvider:
    def __init__(self, inventory: ServiceInventory) -> None:
        self._inventory = inventory

    def incident_metadata(self, metadata: IncidentMetadata) -> dict[str, Any]:
        return metadata.model_dump(mode="json")

    def service_metadata(self, metadata: IncidentMetadata) -> dict[str, Any]:
        info = self._inventory.service(metadata.service)
        if info is None:
            return {}
        return {
            "service": info.name,
            "replicas": info.replicas,
            "upstream": list(info.upstream),
            "downstream": list(info.downstream),
            "key_metrics": list(info.key_metrics),
        }
