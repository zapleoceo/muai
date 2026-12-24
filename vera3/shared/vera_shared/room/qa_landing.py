"""Did a merged pull request really reach master, and is it still there. The caller supplies the GitHub read."""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

Row = dict[str, Any]
Get = Callable[[str, Row], Awaitable[Any]]
#: Key of the answer inside the pull request: "" — in master, otherwise why it does not count.
LANDING = "landing"
PAGE = 100
#: Up to a thousand commits after the branch point. A longer history is refused: an unread revert is not "no revert".
PAGES = 10
_REVERTED = re.compile(r"\bThis reverts commit ([0-9a-f]{7,40})\b", re.IGNORECASE)


async def with_landing(get: Get, repo: str, pull: Row) -> Row:
    """The pull request as is, and for a merged one also `LANDING`."""
    return {**pull, LANDING: await _problem(get, repo, pull)} if pull.get("merged") is True else pull


async def _problem(get: Get, repo: str, pull: Row) -> str:
    source, head, merge = f"/repos/zapleoceo/{repo}", pull["head"]["sha"], pull["merge_commit_sha"]
    commits: list[Row] = []
    for page in range(1, PAGES + 1):
        body = await get(f"{source}/compare/{head}...master", {"per_page": PAGE, "page": page})
        commits += body["commits"]
        if len(commits) >= body["total_commits"] or not body["commits"]:
            break
    # A package (release/*) brings the pull request by its own merge commit: GitHub names that one here.
    reached = body["behind_by"] == 0 if merge == head else any(c["sha"] == merge for c in commits)
    if len(commits) < body["total_commits"]:
        return f"После PR в master больше {PAGE * PAGES} коммитов: проверить, что его не отменили, нельзя."
    if not reached:
        return "GitHub считает PR слитым, но коммита слияния нет в master."
    own = {head, merge}
    if any(_REVERTED.search(c["commit"]["message"]) for c in commits):
        for page in range(1, 4):  # GitHub lists at most 250 commits of a pull request
            rows = await get(f"{source}/pulls/{pull['number']}/commits", {"per_page": PAGE, "page": page})
            own |= {row["sha"] for row in rows}
            if len(rows) < PAGE:
                break
    undo = _reverted_by(commits, own, repo, pull["number"])
    return f"PR слит, но потом отменён в master коммитом {undo}. Сдайте новый PR." if undo else ""


def _reverted_by(commits: list[Row], own: set[str], repo: str, number: int) -> str | None:
    """The revert of this pull request that is still in force. `commits` go from the oldest to the newest."""
    named = re.compile(rf'\ARevert "(?!Revert ").*#{number}\b|^Reverts (?:zapleoceo/{repo})?#{number}\b',
                       re.IGNORECASE | re.MULTILINE)
    later: list[tuple[str, str]] = []  # reverts in force, from the newest
    for commit in reversed(commits):
        sha, message = commit["sha"], commit["commit"]["message"]
        if not (_REVERTED.search(message) or named.search(message)):
            continue
        # A revert that was itself reverted later changes nothing.
        if not any(_names(text, {sha}) for _, text in later):
            later.append((sha, message))
    return next((sha for sha, text in later if _names(text, own) or named.search(text)), None)


def _names(message: str, shas: set[str]) -> bool:
    return any(sha.startswith(found.lower()) for found in _REVERTED.findall(message) for sha in shas)
