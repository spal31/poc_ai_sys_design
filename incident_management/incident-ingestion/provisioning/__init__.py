"""Declarative infrastructure: SQL tables, Kafka topics and consumer groups live in files under this
folder, not in Python. This module only loads and validates them. It imports no driver.

- ``sql/NNN_*.sql``            applied in filename order, every statement idempotent
- ``kafka/topics.json``        topics the service needs
- ``kafka/consumer_groups.json``  consumer groups (they are created implicitly on first join, so this
                               file is the registry of names and subscriptions, and is checked against
                               the topics file)

Apply with ``python -m provisioning.apply`` (see CLAUDE.md).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parent
SQL_DIR = ROOT / "sql"
TOPICS_FILE = ROOT / "kafka" / "topics.json"
CONSUMER_GROUPS_FILE = ROOT / "kafka" / "consumer_groups.json"

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


@dataclass(frozen=True, slots=True)
class TopicSpec:
    name: str
    partitions: int = 3
    replication_factor: int = 1
    config: dict[str, str] = field(default_factory=dict)
    description: str = ""

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("topic name must be non-empty")
        if self.partitions < 1 or self.replication_factor < 1:
            raise ValueError(f"topic {self.name!r}: partitions and replication_factor must be >= 1")


@dataclass(frozen=True, slots=True)
class ConsumerGroupSpec:
    group_id: str
    topics: tuple[str, ...]
    description: str = ""

    def __post_init__(self) -> None:
        if not self.group_id.strip():
            raise ValueError("group_id must be non-empty")
        if not self.topics:
            raise ValueError(f"group {self.group_id!r} must subscribe to at least one topic")


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_topics(path: Path = TOPICS_FILE) -> list[TopicSpec]:
    return [
        TopicSpec(
            name=t["name"],
            partitions=int(t.get("partitions", 3)),
            replication_factor=int(t.get("replication_factor", 1)),
            config={k: str(v) for k, v in t.get("config", {}).items()},
            description=t.get("description", ""),
        )
        for t in _load_json(path)["topics"]
    ]


def load_consumer_groups(path: Path = CONSUMER_GROUPS_FILE, topics: list[TopicSpec] | None = None) -> list[ConsumerGroupSpec]:
    """Groups, checked against ``topics`` (default: ``topics.json``): a group may only use declared topics."""
    known = {t.name for t in (topics if topics is not None else load_topics())}
    groups = [
        ConsumerGroupSpec(g["group_id"], tuple(g["topics"]), g.get("description", ""))
        for g in _load_json(path)["consumer_groups"]
    ]
    for g in groups:
        missing = set(g.topics) - known
        if missing:
            raise ValueError(f"group {g.group_id!r} uses undeclared topic(s): {sorted(missing)}")
    return groups


def sql_files(directory: Path = SQL_DIR) -> list[Path]:
    return sorted(directory.glob("*.sql"))


def split_statements(sql: str) -> list[str]:
    """Split on a semicolon at the end of a line, dropping ``--`` comment lines. Files must not contain
    semicolons inside string literals or function bodies."""
    lines = [ln for ln in sql.splitlines() if not ln.strip().startswith("--")]
    parts = re.split(r";[ \t]*(?:\n|$)", "\n".join(lines))
    return [p.strip() for p in parts if p.strip()]


def load_statements(filename: str, table: str | None = None, *, default_table: str | None = None) -> list[str]:
    """Statements of ``sql/<filename>``. With ``table`` and ``default_table``, every identifier starting
    with ``default_table`` is renamed (so ``outbox_events_pending_idx`` becomes ``<table>_pending_idx``).
    Used by tests that need a throwaway table."""
    statements = split_statements((SQL_DIR / filename).read_text(encoding="utf-8"))
    if table is None or default_table is None or table == default_table:
        return statements
    if not _IDENTIFIER.match(table):
        raise ValueError(f"invalid table name {table!r}")
    pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(default_table)}")
    return [pattern.sub(table, s) for s in statements]
