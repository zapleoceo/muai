"""Receipt version and freshness shared by mark-read and the permission route."""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta

from vera_shared.inbox.contracts import Row
from vera_shared.timeutil import utc_naive_now

NEW = timedelta(hours=1)
# CI keeps its deferred checks; ordinary Gmail waits on a cheap status probe.
TRIAGE_WAITS = (0, 20, 60, 180, 600)
ORDINARY_TRIAGE_WAITS = (5,) * 24 + (15,) * 12 + (60,) * 9 + (20,)
# A checked failed run is asked about again for a day: an owner's wait on its card may pass.
WINDOW = timedelta(hours=24)

def stamp(receipt: Row) -> str:
    """Version of the whole saved decision: any later change gives another one."""
    text = json.dumps(receipt, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def fresh(row: Row, window: timedelta = NEW) -> bool:
    """History is never marked: both the letter and its arrival are recent."""
    since = utc_naive_now() - window
    return all(row.get(key) is not None and row[key] >= since for key in ("at", "received_at"))
