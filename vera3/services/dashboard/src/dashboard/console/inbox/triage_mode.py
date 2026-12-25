"""One switch for the single triage path (docs/server-dispatcher.md). INBOX_TRIAGE=legacy brings the old batch back."""
from __future__ import annotations

from vera_shared import flags

ENV = "INBOX_TRIAGE"


def unified() -> bool:
    """True by default: only the dispatcher's code decides and inbox_items is what everybody reads."""
    return flags.mode(ENV) == "one"
