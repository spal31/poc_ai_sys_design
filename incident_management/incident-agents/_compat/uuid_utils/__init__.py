"""Pure-Python stand-in for the `uuid_utils` package, used only when its compiled extension cannot load.

Provides just what langchain-core and langsmith import: `uuid_utils.compat.uuid7`. See `platform_compat.py`.
"""

from uuid_utils.compat import uuid7

__all__ = ["uuid7"]
