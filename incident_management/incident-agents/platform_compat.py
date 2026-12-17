"""Windows Application Control workaround: fall back to a pure-Python `uuid_utils` when its DLL is blocked.

langchain-core and langsmith import `uuid_utils` (a Rust extension). Where policy blocks that file the import
raises ImportError. Call `ensure_uuid_utils()` before importing langchain/langgraph; it is a no-op when the real
package loads, so Linux/WSL and unrestricted machines keep using it.
"""

import sys
from pathlib import Path

_SHIMS = Path(__file__).resolve().parent / "_compat"


def ensure_uuid_utils() -> bool:
    """Return True if the pure-Python fallback was installed."""
    try:
        import uuid_utils.compat  # noqa: F401
    except ImportError:
        for name in [m for m in sys.modules if m == "uuid_utils" or m.startswith("uuid_utils.")]:
            del sys.modules[name]
        sys.path.insert(0, str(_SHIMS))
        return True
    return False


ensure_uuid_utils()  # importing this module (e.g. via `pytest -p platform_compat`) applies the fallback
