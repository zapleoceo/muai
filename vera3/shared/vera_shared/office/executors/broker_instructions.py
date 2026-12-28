"""Did the pushed branch change files that instruct agents, or carry a patch of protected files?
Then a person reads it before the merge.

The broker refuses agent notes such as CLAUDE.md, but those only point to ordinary documents, which
a run may change. The broker reports just the number of files, so the list is read from GitHub by
the two commits. An unreadable or cut list is stated as such, never taken for "nothing changed".
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from vera_shared.room.qa_source import PROPOSED_PATCH

log = logging.getLogger(__name__)

#: by file name in any directory: a moved document stays an instruction
INSTRUCTION_FILES = {name.casefold(): name for name in (
    "VERA.md", "coordination-protocol.md", "conventions.md", "conftest.py", "CLAUDE.md",
    "CLAUDE.local.md", "AGENTS.md", "AGENTS.override.md", "GEMINI.md")}
#: GitHub returns no more files for one comparison
MAX_COMPARED = 300
UNCHECKED = ("Список изменённых файлов проверить не удалось: до слияния человек должен посмотреть, "
             "не меняются ли инструкции для агентов")
_SHA = re.compile(r"[0-9a-f]{40}")
PROPOSED = "Служебные файлы предложены патчем"


@dataclass(frozen=True)
class NeedsRework:
    """Private checkpoint only. Never put the report or repository paths into a PR."""
    reason: str


def reports_incomplete(detail: str) -> bool:
    """A negative result alone cannot reject code or an ordinary documentation change."""
    return bool(re.search(r"\b(?:не\s+(?:реализован[аоы]?|выполнен[аоы]?|сделан[аоы]?|реализовал[аи]?)"
                          r"|not\s+(?:implemented|completed))\b", detail, re.I))


def _only_handoff(files: list[dict]) -> bool:
    # Do not hide changes to code moved into the handoff directory.
    return all(item.get("status") in (None, "added", "modified") and not item.get("previous_filename")
               and re.fullmatch(r"docs/handoff/[^/]+[.]md", item["filename"], re.I)
               for item in files)


def apply_first(patches: list[str]) -> str:
    return (f"{PROPOSED} ({', '.join(patches)}): до слияния прочитать, выполнить "
            "`git apply --index <патч>` и `git rm -f <патч>`, закоммитить, дождаться CI и сдать новый SHA на ОТК")


def _patches(files: Any) -> list[str]:
    """A path that matched the pattern is the broker's own text, so it may be repeated."""
    if not isinstance(files, list):
        return []
    return sorted(item["filename"] for item in files
                  if isinstance(item, dict) and isinstance(item.get("filename"), str)
                  and item.get("status") != "removed" and PROPOSED_PATCH.fullmatch(item["filename"]))


def read_first(names: list[str]) -> str:
    return (f"Меняет инструкции для агентов ({', '.join(names)}): до слияния их должен прочитать "
            "человек")


def _changed(files: Any) -> set[str] | None:
    """Known names only: a path is the run's own text and is not repeated."""
    if not isinstance(files, list) or not files:
        return None
    found: set[str] = set()
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("filename"), str):
            return None
        for path in (item["filename"], item.get("previous_filename")):
            name = str(path or "").rpartition("/")[2].casefold()
            if name in INSTRUCTION_FILES:
                found.add(INSTRUCTION_FILES[name])
    return found


async def review_notice(client: httpx.AsyncClient, repo_url: str,
                        published: dict[str, Any], *, incomplete: bool = False) -> str | NeedsRework | None:
    """Private rework decision or the public notice. None means no notice is needed."""
    base, head = str(published.get("base_sha") or ""), str(published.get("head_sha") or "")
    unknown = NeedsRework("Исполнитель сообщил о невыполнении, состав правок не подтверждён") if incomplete else UNCHECKED
    if not _SHA.fullmatch(base) or not _SHA.fullmatch(head):
        return unknown
    try:
        r = await client.get(f"{repo_url}/compare/{base}...{head}")
        answer = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        log.warning("office changed files lookup failed: %s", type(exc).__name__)
        return unknown
    files = answer.get("files") if isinstance(answer, dict) else None
    found = _changed(files)
    if incomplete:
        if found is None or len(files) >= MAX_COMPARED:
            return unknown
        if _only_handoff(files):
            return NeedsRework("Вместо реализации передана только записка docs/handoff")
    lines = [read_first(sorted(found))] if found else []
    if patches := _patches(files):
        lines.append(apply_first(patches))
    if not found and (found is None or len(files or ()) >= MAX_COMPARED):
        lines.append(UNCHECKED)
    return ". ".join(lines) or None
