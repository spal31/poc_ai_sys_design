"""The five reasoning agents (Master, Metrics, Logs, RCA, Remedy) plus the shared runner.

Agents never touch stores or infrastructure: they get a rendered context and
gateway-bound tools, and return validated Pydantic output.
"""
