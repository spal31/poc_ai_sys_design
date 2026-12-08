"""Central configuration: env vars with local defaults.

Scenario-specific timeline defaults (start time, baseline and ramp length) live on
each scenario class; the values here apply to every scenario.
"""

import os
from pathlib import Path

SIMULATOR_ROOT = Path(__file__).resolve().parent.parent

CONFIGS_DIR = Path(os.getenv("SIM_CONFIGS_DIR", SIMULATOR_ROOT / "configs"))
OUTPUT_DIR = Path(os.getenv("SIM_OUTPUT_DIR", SIMULATOR_ROOT / "output"))

SEED = int(os.getenv("SIM_SEED", "42"))
DURATION_MINUTES = int(os.getenv("SIM_DURATION_MINUTES", "60"))
STEP_SECONDS = int(os.getenv("SIM_STEP_SECONDS", "15"))  # matches Prometheus scrape interval

# Live mode: healthy for LIVE_HEALTHY_SECONDS, incident for LIVE_INCIDENT_SECONDS, repeat.
LIVE_STEP_SECONDS = int(os.getenv("SIM_LIVE_STEP_SECONDS", "5"))  # matches infra/prometheus scrape_interval
LIVE_HEALTHY_SECONDS = int(os.getenv("SIM_LIVE_HEALTHY_SECONDS", "180"))
LIVE_INCIDENT_SECONDS = int(os.getenv("SIM_LIVE_INCIDENT_SECONDS", "60"))
METRICS_HOST = os.getenv("SIM_METRICS_HOST", "0.0.0.0")  # Prometheus scrapes from a container
METRICS_PORT = int(os.getenv("SIM_METRICS_PORT", "9100"))
ELASTICSEARCH_URL = os.getenv("SIM_ELASTICSEARCH_URL", "http://localhost:9200")
ELASTICSEARCH_INDEX = os.getenv("SIM_ELASTICSEARCH_INDEX", "logs-payments-live")
