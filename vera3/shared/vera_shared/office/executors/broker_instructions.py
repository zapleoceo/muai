"""Did the pushed branch change files that instruct agents, or carry a patch of protected files?
Then a person reads it before the merge.

The broker refuses agent notes such as CLAUDE.md, but those only point to ordinary documents, which
a run may change. The broker reports just the number of files, so the list is read from GitHub by
the two commits. An unreadable or cut list is stated as such, never taken for "nothing changed".
"""
from __future__ import annotations

import logging
import re
from typing import Any

import httpx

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
#: the broker's patch of the files it did not commit in place (AIbroker, executor_publish.py)
_PATCH = re.compile(r"office-proposed/run-[0-9]+\.patch")
PROPOSED = "Служебные файлы предложены патчем"


def apply_first(patches: list[str]) -> str:
    return (f"{PROPOSED} ({', '.join(patches)}): до слияния прочитать, выполнить "
            "`git apply --index <патч>` и `git rm -f <патч>`, закоммитить и дождаться CI")


def _patches(files: Any) -> list[str]:
    """A path that matched the pattern is the broker's own text, so it may be repeated."""
    if not isinstance(files, list):
        return []
    return sorted(item["filename"] for item in files
                  if isinstance(item, dict) and isinstance(item.get("filename"), str)
                  and item.get("status") != "removed" and _PATCH.fullmatch(item["filename"]))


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
                        published: dict[str, Any]) -> str | None:
    """The line for the PR and the card; None means the full list holds no such file."""
    base, head = str(published.get("base_sha") or ""), str(published.get("head_sha") or "")
    if not _SHA.fullmatch(base) or not _SHA.fullmatch(head):
        return UNCHECKED
    try:
        r = await client.get(f"{repo_url}/compare/{base}...{head}")
        answer = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        log.warning("office changed files lookup failed: %s", type(exc).__name__)
        return UNCHECKED
    files = answer.get("files") if isinstance(answer, dict) else None
    found = _changed(files)
    lines = [read_first(sorted(found))] if found else []
    if patches := _patches(files):
        lines.append(apply_first(patches))
    if not found and (found is None or len(files or ()) >= MAX_COMPARED):
        lines.append(UNCHECKED)
    return ". ".join(lines) or None
