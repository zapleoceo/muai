"""Bind work cards to revision evidence without inferring a repository from a bare number."""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.janitor.prs import PrRef, find_prs
from vera_shared.room import qa
from vera_shared.room.owner_block import LastEvent
from vera_shared.room.personal import is_personal

REPOS = {repo.lower(): f"zapleoceo/{repo}" for repo in qa.REPOS}
# Consume an explicit repository/URL as part of the same exact-SHA reference.
# A bare #number may still use the card's project, unless the number is ambiguous.
REPO_NAMES = "|".join(re.escape(name) for name in REPOS)
EXACT = re.compile(
    r"(?<![\w/.-])(?:"
    r"(?:https?://)?github\.com/(?P<url_repo>[a-z0-9_.-]+/[a-z0-9_.-]+)/pull/"
    rf"|(?P<short_repo>[a-z0-9_.-]+/[a-z0-9_.-]+|{REPO_NAMES})[ \t]*#"
    r"|#)(?P<number>[1-9]\d{0,6})\b(?:\s+exact\s*(?P<sha>[0-9a-f]{8,40})\b)?",
    re.IGNORECASE,
)
Key = tuple[str, str]


@dataclass(frozen=True)
class Link:
    repo: str
    number: int
    expected: str = ""
    check: str = ""
    inferred: bool = False


def links(row: Task, event: LastEvent | None) -> list[Link]:
    if is_personal(row):
        return []
    kind = event[1] if event else None
    data = (event[3] or {}) if event else {}
    refs = [ref.get("ref") for ref in row.refs or () if isinstance(ref, dict)]
    texts = [row.last_progress_text or "", row.waiting_reason or ""]
    found = set(find_prs([s for s in refs if isinstance(s, str)] + texts, REPOS))
    bound = {}
    bare = []
    allowed = {full.lower(): full for full in REPOS.values()}
    # A reference and its exact SHA must come from the same persisted field.
    for match in (match for text in texts for match in EXACT.finditer(text)):
        number, sha = int(match["number"]), (match["sha"] or "").lower()
        if qualifier := match["url_repo"] or match["short_repo"]:
            name = qualifier.lower()
            repo = allowed.get(name) if "/" in name else REPOS.get(name)
            if repo:
                ref = PrRef(repo, number)
                found.add(ref)
                if sha:
                    bound.setdefault(ref, Link(repo.split("/")[1], number, sha))
        elif sha:
            bare.append((number, sha))
    if project := REPOS.get((row.project or "").lower()):
        for number, sha in bare:
            if any(ref.number == number and ref.repo != project for ref in found):
                continue
            ref = PrRef(project, number)
            bound.setdefault(ref, Link(project.split("/")[1], number, sha, inferred=ref not in found))
    if (kind and kind != "qa_required" and data.get("repo") in qa.REPOS and type(data.get("pr")) is int
            and data["pr"] > 0 and qa.SHA.fullmatch(str(data.get("sha"))) and data.get("project") == row.project):
        ref = PrRef("zapleoceo/" + data["repo"], data["pr"])
        bound[ref] = Link(data["repo"], ref.number, data["sha"], kind)
    for ref in sorted(found):
        if ref.number:
            bound.setdefault(ref, Link(ref.repo.split("/")[1], ref.number))
    return list(bound.values())


async def bindings(db: AsyncSession, rows: list[Task]) -> dict[Key, list[Link]]:
    visible = {(r.room, r.task_id): r for r in rows if not is_personal(r)}
    if not visible:
        return {}
    latest = (select(func.max(Event.id)).where(Event.kind.in_(qa.KINDS),
              tuple_(Event.room, Event.task_id).in_(visible.keys())).group_by(Event.room, Event.task_id))
    events: dict[Key, LastEvent] = {(e.room, e.task_id): (e.id, e.kind, e.at, e.data)
                                   for e in await db.scalars(select(Event).where(Event.id.in_(latest)))}
    return {key: links(row, events.get(key)) for key, row in visible.items()}
