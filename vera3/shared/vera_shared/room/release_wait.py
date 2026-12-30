"""A PR explicitly awaited by its own card stays with release coordination."""
from __future__ import annotations

import re

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.janitor.prs import PrRef, find_prs, known_repos
from vera_shared.room.personal import is_personal

_MARK = "Выпуск PR "
_EVIDENCE = "\nСверка GitHub: "
CLOSED_UNMERGED = "закрыт без слияния, решение у координатора"
_PR_URL = r"https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9]\d{0,6}\b"
_PR_REF = rf"{_PR_URL}|#[1-9]\d{{0,6}}\b"
_WAIT = re.compile(
    r"^(?:жд[её]м\s+(?:(?:завершени[ея]|результат(?:а)?|полного|полный|выпуска|ревью|выкладки)\s+)*"
    r"(?:CI\s+)?|GitHub\s+CI\s+)(?:PR\s+)?"
    rf"(?P<ref>{_PR_REF})",
    re.IGNORECASE,
)
_EXACT = re.compile(r"[, \t]+(?:SHA|head|на|exact)[ \t]+(?P<sha>[\da-f]{7,40})\b", re.IGNORECASE)
_HAND_IN = re.compile(
    r"\b(?:реализация|правка|работа|изменение)(?:[ \t]+[a-z]{2,8}-\d{1,6})?"
    r"[ \t]+(?:опубликован[аоы]?|сдан[аоы]?)[ \t]+в[ \t]+(?:PR[ \t]+)?"
    rf"(?P<ref>{_PR_REF})", re.IGNORECASE,
)


def _reference(value: str, repo: str) -> PrRef | None:
    if value.startswith("#"):
        return PrRef(repo, int(value[1:]))
    refs = find_prs([value], {repo.split("/", 1)[1].lower(): repo})
    return refs[0] if len(refs) == 1 else None


def project_repo(project: str | None) -> str:
    """Короткое имя репозитория проекта строчными буквами."""
    name = (project or "").strip().casefold()
    return {"office": "muai", "vera": "muai", "vera3": "muai", "вера": "muai", "veranda": "veranda_my"}.get(name, name)


def _repo(row: RoomTaskRow) -> str | None:
    short = project_repo(row.project)
    return known_repos().get(short, "zapleoceo/veranda_my" if short == "veranda_my" else None)


def exact_release_report(row: RoomTaskRow) -> tuple[PrRef, str] | None:
    """A report can identify one PR revision. Its CI result still comes only from GitHub."""
    if is_personal(row) or not (repo := _repo(row)) or not (report := row.last_progress_text):
        return None
    candidates = set()
    for link in re.finditer(_PR_REF, report):
        exact = _EXACT.match(report, link.end())
        if exact and len(exact["sha"]) == 40 and (ref := _reference(link[0], repo)):
            candidates.add((ref, exact["sha"].lower()))
    return next(iter(candidates)) if len(candidates) == 1 else None


def _submitted(row: RoomTaskRow, ref: PrRef, sha: str) -> bool:
    report = (row.last_progress_text or "").casefold()
    for hand_in in _HAND_IN.finditer(report):
        exact = _EXACT.match(report, hand_in.end())
        if (exact and _reference(hand_in["ref"], ref.repo) == ref
                and exact["sha"] == sha.casefold()):
            return True
    return False


def release_ref(row: RoomTaskRow) -> PrRef | None:
    if not row.waiting_until or not getattr(row, "project", None) or is_personal(row):
        return None
    original, _, result = (getattr(row, "waiting_reason", None) or "").partition(_EVIDENCE)
    if result == CLOSED_UNMERGED:
        return None
    reason = original.strip()
    repo = _repo(row)
    if not repo:
        return None
    if reason.startswith(_MARK):
        match = re.match(_PR_URL, reason.removeprefix(_MARK), re.IGNORECASE)
        return _reference(match[0], repo) if match else None
    if (match := _WAIT.match(reason)) and (sha := _EXACT.match(reason, match.end())):
        ref = _reference(match["ref"], repo)
        if ref and _submitted(row, ref, sha["sha"]):
            return ref
    return None


def release_reason(reason: str, stage: str) -> str:
    return f"{reason.partition(_EVIDENCE)[0]}{_EVIDENCE}{stage}"
