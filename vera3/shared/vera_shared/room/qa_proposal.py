"""Is every file a pull request only proposed really in the reviewed revision?

A server executor proposes the files CI executes as `office-proposed/run-<id>.patch`
(AIbroker, executor_publish.py). Removing that file must not pass for applying it: each proposed
file has to be, blob and mode, what the patch starts from where it was added, and what the patch
makes of it in the very revision under review. Anything that cannot be read in full refuses. Reads only.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Awaitable, Callable
from typing import Any

from vera_shared.room.qa_source import PROPOSED_PATCH

#: (path, params) -> parsed JSON, None for 404
Read = Callable[[str, dict], Awaitable[Any]]
#: (blob, mode) of a file; None: the file is absent; a None blob: the blob does not change
Entry = tuple[str | None, str] | None
_PAGE, _PAGES = 100, 3           # GitHub lists at most 250 commits of a pull request
_FILES = 300                     # of one commit in one answer; more would be cut off
#: only a branch of a server executor carries proposals; other pull requests cost no extra request
_BRANCH = "office/"
_HEADER = re.compile(r"a/(.+) b/\1")
_INDEX = re.compile(r"^index ([0-9a-f]{40})\.\.([0-9a-f]{40})(?: (\d{6}))?$", re.MULTILINE)
_MODE = re.compile(r"^(old|new|new file|deleted file) mode (\d{6})$", re.MULTILINE)
UNPROVEN = ("Предложение патча office-proposed/ в этом PR не подтверждено: {why}. Сданная ревизия должна "
            "содержать ровно предложенное (git apply --index, патч удалить); изменить или отклонить его — "
            "отдельным PR из ветки без патча.")


class _Refused(Exception):
    pass


def proposed_changes(patch: str) -> dict[str, tuple[Entry, Entry]] | None:
    """Path -> (before, after) of the patch; None if the patch cannot be read for sure."""
    found: dict[str, tuple[Entry, Entry]] = {}
    for part in re.split(r"^diff --git ", patch, flags=re.MULTILINE)[1:]:
        head = part.partition("\n@@")[0]
        header, index = _HEADER.fullmatch(head.partition("\n")[0]), _INDEX.search(head)
        modes = dict(_MODE.findall(head))
        if not header:
            return None
        if "new file" in modes and index:
            found[header[1]] = (None, (index[2], modes["new file"]))
        elif "deleted file" in modes and index:
            found[header[1]] = ((index[1], modes["deleted file"]), None)
        elif index and index[3]:
            found[header[1]] = ((index[1], index[3]), (index[2], index[3]))
        elif "old" in modes and "new" in modes:
            found[header[1]] = ((index[1] if index else None, modes["old"]),
                                (index[2] if index else None, modes["new"]))
        else:
            return None
    return found or None


async def _tree(read: Read, source: str, ref: str) -> dict[str, tuple[str, str]]:
    tree = await read(f"{source}/git/trees/{ref}", {"recursive": "1"})
    if not tree or tree.get("truncated") is not False:
        raise _Refused(f"GitHub не отдал дерево {ref[:8]} полностью")
    # directories stay: a deleted file whose path became a directory is not a deletion
    return {item["path"]: (item["sha"], item["mode"]) for item in tree["tree"]}


def _starts_from(state: Entry, before: Entry) -> bool:
    if state and before and before[0] is None:      # only the mode changes: any blob, that mode
        return state[1] == before[1]
    return state == before


async def _own_commits(read: Read, source: str, number: int, expected: int) -> list[str]:
    own: list[str] = []
    for page in range(1, _PAGES + 1):
        batch = await read(f"{source}/pulls/{number}/commits", {"per_page": _PAGE, "page": page}) or []
        own.extend(item["sha"] for item in batch)
        if len(batch) < _PAGE:
            break
    if len(own) < expected:
        raise _Refused("GitHub отдал не все коммиты PR")
    return own


async def _added_patches(read: Read, source: str, number: int, pull: dict) -> list[tuple[str, str]]:
    """(commit, patch) for every patch a commit of this pull request brought, oldest first."""
    touched = await read(f"{source}/commits",
                         {"sha": pull["head"]["sha"], "path": "office-proposed", "per_page": _PAGE})
    if touched == []:
        return []
    if touched is None or len(touched) >= _PAGE:
        raise _Refused("GitHub отдал не всю историю office-proposed/")
    own = await _own_commits(read, source, number, pull["commits"])
    named = {item["sha"] for item in touched}
    found = []
    for sha in (sha for sha in own if sha in named):
        commit = await read(f"{source}/commits/{sha}", {})
        if not commit or len(commit["files"]) >= _FILES:
            raise _Refused(f"GitHub отдал не все файлы коммита {sha[:8]}")
        for file in commit["files"]:
            if file["status"] == "removed" or not PROPOSED_PATCH.fullmatch(file["filename"]):
                continue
            if file["status"] != "added":
                raise _Refused(f"{file['filename']} изменён после публикации")
            found.append((sha, file["filename"]))
    return found


async def _check(read: Read, source: str, number: int, pull: dict) -> None:
    wanted: dict[str, Entry] = {}
    for sha, patch in await _added_patches(read, source, number, pull):
        tree = await _tree(read, source, sha)
        stored = await read(f"{source}/git/blobs/{tree[patch][0]}", {}) if patch in tree else None
        text = base64.b64decode(stored["content"]).decode("utf-8", "replace") if stored else ""
        if (changes := proposed_changes(text)) is None:
            raise _Refused(f"{patch} не удалось прочитать")
        for path, (before, after) in changes.items():
            was = tree.get(path)
            if not _starts_from(was, before):
                raise _Refused(f"{patch} не соответствует исходному {path}")
            # a later proposal for the same file must continue the earlier one, or one of the two is lost
            if path in wanted and not _starts_from(wanted[path], before):
                raise _Refused(f"{patch} не продолжает прежнее предложение для {path}")
            if after and after[0] is None:          # only the mode changes
                after = (was[0], after[1]) if was else after
            wanted[path] = after
    if wanted:
        final = await _tree(read, source, pull["head"]["sha"])
        for path, entry in wanted.items():
            if final.get(path) != entry:
                raise _Refused(f"{path} в сданной ревизии не совпадает с предложенным")


async def dropped_unapplied(read: Read, source: str, number: int, pull: dict) -> str | None:
    """Why a proposal of this pull request is not accepted; None if there is nothing to object."""
    # adding and removing a patch takes two commits: a single-commit change costs no extra request
    if not str(pull["head"].get("ref") or "").startswith(_BRANCH) or (pull.get("commits") or 0) < 2:
        return None
    try:
        await _check(read, source, number, pull)
    except _Refused as refused:
        return UNPROVEN.format(why=refused)
    return None
