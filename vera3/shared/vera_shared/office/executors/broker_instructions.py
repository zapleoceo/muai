"""Does the pushed branch carry a patch of protected files, or only a handoff note instead of the work?
Protected patches must be applied before the merge.

The broker reports just the number of files, so the list is read from GitHub by the two commits.
An unreadable or cut list is stated as such, never taken for "nothing changed".
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from vera_shared.room.qa_source import PROPOSED_PATCH

log = logging.getLogger(__name__)

#: GitHub returns no more files for one comparison
MAX_COMPARED = 300
UNCHECKED = "Список изменённых файлов проверить не удалось"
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
            "`git apply --index <патч>` и `git rm -f <патч>`, закоммитить, дождаться CI и сдать новый SHA")


def _patches(files: Any) -> list[str]:
    """A path that matched the pattern is the broker's own text, so it may be repeated."""
    if not isinstance(files, list):
        return []
    return sorted(item["filename"] for item in files
                  if isinstance(item, dict) and isinstance(item.get("filename"), str)
                  and item.get("status") != "removed" and PROPOSED_PATCH.fullmatch(item["filename"]))


def _complete(files: Any) -> bool:
    """The whole list of changed files was read."""
    return (isinstance(files, list) and 0 < len(files) < MAX_COMPARED
            and all(isinstance(item, dict) and isinstance(item.get("filename"), str) for item in files))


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
    if incomplete:
        if not _complete(files):
            return unknown
        if _only_handoff(files):
            return NeedsRework("Вместо реализации передана только записка docs/handoff")
    lines: list[str] = []
    if patches := _patches(files):
        lines.append(apply_first(patches))
    if not _complete(files):
        lines.append(UNCHECKED)
    return ". ".join(lines) or None
