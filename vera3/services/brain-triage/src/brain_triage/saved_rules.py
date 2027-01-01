"""The owner's rules for the events of one triage call, from the common instruction table."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from vera_shared.db.models import EventRow
from vera_shared.inbox.instructions import collect, keys, titled
from vera_shared.redact_view import redact_view


async def saved_rules(rows: Sequence[EventRow]) -> str:
    """An addition to the instruction. In a batch every text names its events: other chats must not follow it.

    A database error is raised: the event is triaged again later instead of losing the owner's rule in silence.
    """
    groups: dict[Any, tuple[dict[str, Any], list[int]]] = {}
    for row in rows:
        facts = {"event": {"source": row.source, "meta": row.metadata_ or {}}}
        if wanted := keys(facts):
            groups.setdefault(wanted, (facts, []))[1].append(row.id)
    parts = []
    for facts, ids in groups.values():
        if text := titled(await collect(facts)):
            scope = f"Только для событий {', '.join(map(str, ids))}. " if len(rows) > 1 else ""
            parts.append(f"\n\n{scope}{redact_view(text)}")
    return "".join(parts)
