"""Adapter exposing memory services to tool handlers."""

from dataclasses import dataclass

from guardrails.inventory import ServiceInventory
from memory.memory_service import MemoryService
from memory.protocols import ActiveMemoryStore, DurableKnowledgeStore


@dataclass(frozen=True)
class MemoryAdapter:
    active: ActiveMemoryStore
    durable: DurableKnowledgeStore
    service: MemoryService
    inventory: ServiceInventory
