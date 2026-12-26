"""A PR explicitly awaited by its own card stays with release coordination."""
from __future__ import annotations

import re

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.janitor.prs import PrRef, find_prs, known_repos
from vera_shared.room.personal import is_personal

_MARK = "Выпуск PR "
_WAIT = re.compile(
    r"^(?:жд[её]м\s+(?:(?:завершени[ея]|результат(?:а)?|полного|полный|выпуска|ревью|выкладки)\s+)*"
    r"(?:CI\s+)?|GitHub\s+CI\s+)(?:PR\s+)?"
    r"(?P<ref>https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9]\d{0,6}\b|#[1-9]\d{0,6}\b)",
    re.IGNORECASE,
)
_EXACT = re.compile(r"\b(?:(?:exact\s+)?(?:SHA|head|на|exact)\s+[\da-f]{7,40}|[\da-f]{40})\b",
                    re.IGNORECASE)
_STAGE_WORD = re.compile(r"\b(?:ci|pr|ревью|выпуска|выкладки)\b", re.IGNORECASE)


def release_ref(row: RoomTaskRow) -> PrRef | None:
    if not row.waiting_until or not getattr(row, "project", None) or is_personal(row):
        return None
    reason = (getattr(row, "waiting_reason", None) or "").strip()
    project = (row.project or "").strip().casefold()
    short = {"office": "muai", "vera": "muai", "vera3": "muai", "veranda": "veranda_my"}.get(
        project, project)
    repo = known_repos().get(short)
    if not repo:
        return None
    if reason.startswith(_MARK):
        value = reason.removeprefix(_MARK).split(" — ", 1)[0]
    elif match := _WAIT.match(reason):
        value = match["ref"]
        if value.startswith("#"):
            if (not _STAGE_WORD.search(reason, 0, match.start("ref"))
                    or not _EXACT.search(reason, match.end())):
                return None
            return PrRef(repo, int(value[1:]))
    else:
        return None
    refs = find_prs([value], {repo.split("/", 1)[1].lower(): repo})
    return refs[0] if len(refs) == 1 else None


def release_reason(ref: PrRef, stage: str) -> str:
    return f"{_MARK}{ref.url} — {stage}"
