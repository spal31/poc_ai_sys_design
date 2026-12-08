"""Loads the system context YAML (configs/) so generated telemetry matches the configured limits."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class SystemConfigs:
    payment_service: dict
    postgres: dict
    redis: dict

    @classmethod
    def load(cls, configs_dir: Path) -> "SystemConfigs":
        def read(name: str) -> dict:
            path = configs_dir / name
            if not path.is_file():
                raise FileNotFoundError(f"config file not found: {path}")
            return yaml.safe_load(path.read_text(encoding="utf-8")) or {}

        return cls(
            payment_service=read("payment-service.yaml"),
            postgres=read("postgres.yaml"),
            redis=read("redis.yaml"),
        )


def lookup(cfg: dict, dotted: str) -> Any:
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(f"config key not found: {dotted}")
        node = node[part]
    return node


_SIZE_UNITS_MB = {"kb": 1 / 1024, "mb": 1, "gb": 1024}


def size_to_mb(value: str | int) -> float:
    """Redis-style memory size ('512mb', '1gb', or bytes) to megabytes."""
    if isinstance(value, int):
        return value / (1024 * 1024)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(kb|mb|gb)\s*", str(value).lower())
    if not m:
        raise ValueError(f"unrecognized memory size: {value!r}")
    return float(m.group(1)) * _SIZE_UNITS_MB[m.group(2)]
