"""Makes the sibling `incident-agents/` source importable (it is not an installed package).

The agents project uses top-level packages (`workflow`, `bootstrap`, ...), so its folder goes on `sys.path`,
exactly as its own `conftest.py` does. Evaluation depends on agents, never the reverse.
"""

import sys
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parents[1]
AGENTS_ROOT = EVAL_ROOT.parent / "incident-agents"
SIMULATOR_ROOT = EVAL_ROOT.parent / "incident-simulator"


def ensure_agents_importable() -> None:
    root = str(AGENTS_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from platform_compat import ensure_uuid_utils

    ensure_uuid_utils()
