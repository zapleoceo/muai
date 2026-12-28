"""Was a proposal patch that left a pull request really applied?

A server executor only proposes the files CI executes, as `office-proposed/run-<id>.patch`
(AIbroker, executor_publish.py). Deleting or renaming that file must not pass for doing it: at the
commit that drops the patch every proposed file has to be exactly what the patch says. Reads only.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

from vera_shared.room.qa_source import PROPOSED_PATCH

#: (path, params) -> parsed JSON, None for 404
Read = Callable[[str, dict], Awaitable[Any]]
_PAGE, _PAGES = 100, 3           # GitHub lists at most 250 commits of a pull request
#: only a branch of a server executor carries proposals; other pull requests cost no extra request
_BRANCH = "office/"
_HEADER = re.compile(r"a/(.+) b/\1")
_INDEX = re.compile(r"^index [0-9a-f]{40}\.\.([0-9a-f]{40})", re.MULTILINE)
UNPROVEN = ("Патч {patch} убран из PR без применения: {why}. Выполните git apply --index, удалите патч тем же "
            "коммитом; чтобы отклонить предложение, откройте PR из ветки без него.")


def proposed_blobs(patch: str) -> dict[str, str | None] | None:
    """Path -> blob the patch makes of it (None: deleted); None if the patch cannot be read for sure."""
    found: dict[str, str | None] = {}
    for part in re.split(r"^diff --git ", patch, flags=re.MULTILINE)[1:]:
        header, index = _HEADER.fullmatch(part.partition("\n")[0]), _INDEX.search(part)
        if not header or not index:
            return None
        found[header[1]] = None if not index[1].strip("0") else index[1]
    return found or None


async def _content(read: Read, source: str, path: str, ref: str) -> dict | None:
    return await read(f"{source}/contents/{quote(path)}", {"ref": ref})


async def dropped_unapplied(read: Read, source: str, number: int, pull: dict) -> str | None:
    """Why a removed proposal of this pull request is not accepted; None if there is nothing to object."""
    # adding and removing a patch takes two commits: a single-commit change costs no extra request
    if not str(pull["head"].get("ref") or "").startswith(_BRANCH) or (pull.get("commits") or 0) < 2:
        return None
    head = pull["head"]["sha"]
    touched = await read(f"{source}/commits", {"sha": head, "path": "office-proposed", "per_page": _PAGE})
    if not touched:
        return None
    own: set[str] = set()
    for page in range(1, _PAGES + 1):
        batch = await read(f"{source}/pulls/{number}/commits", {"per_page": _PAGE, "page": page}) or []
        own.update(item["sha"] for item in batch)
        if len(batch) < _PAGE:
            break
    for item in touched:
        if item["sha"] not in own:
            continue
        commit = await read(f"{source}/commits/{item['sha']}", {})
        for file in commit["files"]:
            patch = str(file.get("previous_filename") or file["filename"])
            if file["status"] not in ("removed", "renamed") or not PROPOSED_PATCH.fullmatch(patch):
                continue
            if why := await _not_applied(read, source, patch, commit):
                return UNPROVEN.format(patch=patch, why=why)
    return None


async def _not_applied(read: Read, source: str, patch: str, commit: dict) -> str | None:
    stored = await _content(read, source, patch, commit["parents"][0]["sha"])
    text = base64.b64decode(stored["content"]).decode("utf-8", "replace") if stored else ""
    if (blobs := proposed_blobs(text)) is None:
        return "сам патч прочитать не удалось"
    for path, blob in blobs.items():
        now = await _content(read, source, path, commit["sha"])
        if (now or {}).get("sha") != blob:
            return f"{path} не совпадает с предложенным"
    return None
