"""Deterministic evidence ids so a retried tool call yields the same references."""

import hashlib


def make_evidence_id(prefix: str, *parts: object) -> str:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
    return f"{prefix}-{digest[:32].upper()}"
