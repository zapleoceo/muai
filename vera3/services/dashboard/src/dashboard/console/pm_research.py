"""Project context for a PM turn. No neighbouring text, identifier, path or URL leaves Room."""
from __future__ import annotations

import re
from collections import Counter
from itertools import pairwise

from sqlalchemy import func, or_, select
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.personal import private_project

from dashboard.console import pm_first_pass
from dashboard.console.studio_team import state as st


async def research(row: dict) -> list[dict] | None:
    project, key = row["project"], row["id"]
    if private_project(project) or is_jira_only(project, key):
        return None if "room_event_id" in row else []
    room = office_room()
    scope = (Task.room == room, Task.project == project, Task.personal.is_(False), Task.task_id != key)
    async with st._use() as db:
        context = []
        if "room_event_id" in row or row.get("ci_event_id") or row.get("estimate_pending"):
            card = await db.get(Task, (room, key))
            if "room_event_id" in row and not await pm_first_pass.current(db, card, row):
                return None
            if card and card.project == project and not card.personal:
                deps = set(card.depends_on or ())
                states = Counter(await db.scalars(select(Task.status).where(
                    *scope, Task.task_id.in_(deps)))) if deps else Counter()
                context.append({"dependencies": dict(states), "unknown": len(deps) - sum(states.values()),
                                "files": len(card.paths or ())})
        # Compare only phrases in the incoming order. Never prompt with text from an adjacent card.
        words = re.findall(r"\w{4,}", row["title"])
        phrases = [" ".join(pair) for pair in pairwise(words)][:4]
        match = or_(Task.title == row["title"], *(Task.title.contains(p) for p in phrases))
        counts = await db.execute(select(Task.status, func.count()).where(
            *scope, match, Task.status != "cancelled").group_by(Task.status))
        return [*context, {"similar_titles": dict(counts.all())}]
