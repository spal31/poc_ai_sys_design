"""Loads simulator runbooks (markdown) into RunbookRecords."""

import re
from pathlib import Path

from memory.schemas import RunbookRecord

_FIELD = re.compile(r"^\|\s*(Runbook ID|Services)\s*\|\s*(.+?)\s*\|\s*$", re.MULTILINE)
_TITLE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_MAX_BODY = 6000


def load_runbooks(directory: Path) -> list[RunbookRecord]:
    records: list[RunbookRecord] = []
    for path in sorted(directory.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        fields = dict(_FIELD.findall(text))
        title = _TITLE.search(text)
        if "Runbook ID" not in fields or title is None:
            continue  # README and other non-runbook files
        records.append(
            RunbookRecord(
                runbook_id=fields["Runbook ID"],
                title=title.group(1)[:200],
                services=tuple(s.strip() for s in fields.get("Services", "").split(",") if s.strip()),
                body=text[:_MAX_BODY],
            )
        )
    return records
