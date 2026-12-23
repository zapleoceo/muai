"""One synthetic mailing that may be marked read, for unit and PostgreSQL tests."""
from __future__ import annotations

MAILBOX = "owner@example.test"


def letter(**changes):
    """An admitted row and receipt; `part__name=value` changes one field."""
    row = {"source": "gmail", "account": MAILBOX, "project": "personal", "status": "done",
           "nature": "world_event", "importance": 10,
           "content": "Weekly digest of garden ideas https://example.test/a?utm=1",
           "meta": {"bulk": ["list-unsubscribe"], "direction": "received", "subject": "Garden ideas"},
           "triage": {"needs_action": False, "topics": ["новости"],
                      "signals": [{"type": "news", "summary": "garden", "date": None}]}}
    receipt = {"decision": "noise", "reaction": "noise", "importance": 10, "task_id": None}
    for key, value in changes.items():
        part, _, name = key.partition("__")
        if not name:
            row[part] = value
        elif part == "receipt":
            receipt[name] = value
        else:
            row[part] = {**row[part], name: value}
    return row, receipt
