"""One switch for the single triage path (docs/server-dispatcher.md). INBOX_TRIAGE=legacy brings the old batch back."""
from __future__ import annotations

import os

ENV = "INBOX_TRIAGE"
MODES = ("one", "legacy")


def unified() -> bool:
    """True by default: only the dispatcher's code decides and inbox_items is what everybody reads."""
    value = os.getenv(ENV, "one").strip().lower() or "one"
    if value not in MODES:
        raise ValueError(f"{ENV}={value!r}: ожидается one или legacy")
    return value == "one"
