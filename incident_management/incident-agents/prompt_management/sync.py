"""Push the repository's default prompts to Langfuse as new, unpromoted versions.

Governance: this only creates versions under a non-production label (default `staging`).
A human promotes a version to `production` in Langfuse. Existing text is never overwritten:
Langfuse prompts are immutable and a changed default becomes a new version.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class SyncItem:
    name: str
    action: Literal["create", "unchanged"]
    reason: str


def _latest_text(client: Any, name: str) -> str | None:  # noqa: ANN401
    try:
        return str(client.get_prompt(name, label="latest", type="text", cache_ttl_seconds=0).prompt)
    except Exception as err:  # noqa: BLE001
        if type(err).__name__ == "NotFoundError":
            return None
        raise


def sync_prompts(
    client: Any,  # noqa: ANN401
    defaults: Mapping[str, str],
    *,
    label: str = "staging",
    apply: bool = False,
) -> list[SyncItem]:
    """Compare each default with Langfuse's latest version; create a version if it differs.

    With `apply=False` (the default) nothing is written."""
    if label.strip().casefold() in {"production", "latest"}:
        raise ValueError("Refusing to label a synced prompt `production` or `latest`; promote it in Langfuse.")
    items: list[SyncItem] = []
    for name, text in defaults.items():
        current = _latest_text(client, name)
        if current == text:
            items.append(SyncItem(name, "unchanged", "latest version matches the local default"))
            continue
        reason = "missing in Langfuse" if current is None else "differs from the latest version"
        if apply:
            client.create_prompt(
                name=name, prompt=text, labels=[label], type="text",
                commit_message="Synced from incident-agents local defaults",
            )
        items.append(SyncItem(name, "create", reason))
    return items
