"""Evaluation layer for the incident agents: deterministic evaluators, LLM judges, offline experiments
and a runtime worker. See README.md and CODE_GUIDE.md."""

from incident_eval.paths import ensure_agents_importable

ensure_agents_importable()
