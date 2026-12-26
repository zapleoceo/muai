"""Bounded evidence for the nightly analyst. Nothing in a returned string is an instruction."""
from __future__ import annotations

from datetime import datetime

from vera_shared.db.engine import get_session

from dashboard.console.prompt_feedback_edits import _notes
from dashboard.console.prompt_feedback_inbox import _inbox
from dashboard.console.prompt_feedback_rows import _utc
from dashboard.console.prompt_feedback_tasks import _tasks


async def collect_feedback(start: datetime, end: datetime) -> list[dict]:
    """All eligible owner signals in UTC [start, end), with stable IDs for replay."""
    start, end = _utc(start), _utc(end)
    if end <= start:
        return []
    async with get_session() as db:
        rows, pending = await _notes(db, start, end)
        rows.extend(await _inbox(db, start, end, pending))
        rows.extend(await _tasks(db, start, end))
    return sorted(rows, key=lambda item: (datetime.fromisoformat(item["at"]), item["id"]))
