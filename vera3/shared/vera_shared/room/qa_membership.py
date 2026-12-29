"""Compare a locked submission with an independently verified release inventory.

This check never grants approval. Only 'review' permits ordinary QA to proceed.
An unavailable inventory is distinct from a verified empty inventory.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from vera_shared.room.qa import SHA


@dataclass(frozen=True)
class Source:
    task_id: str
    pr: int
    sha: str


@dataclass(frozen=True)
class Inventory:
    repo: str
    pr: int
    head: str
    tree: str
    sources: tuple[Source, ...]


def inclusion(base: Mapping[str, str], source: Mapping[str, str],
              final: Mapping[str, str], *, complete: bool) -> Literal["included", "removed", "unknown"]:
    """Compare trusted Git trees using full relative paths and mode/type/object entries.

    Missing keys denote deleted paths ONLY in complete trees. A shared file changed
    after the merge needs independent evidence, even when the source is an ancestor.
    """
    if not complete:
        return "unknown"
    changed = {p for p in base.keys() | source.keys() if base.get(p) != source.get(p)}
    if not changed:
        return "unknown"
    if all(final.get(p) == source.get(p) for p in changed):
        return "included"
    if all(final.get(p) == base.get(p) for p in changed):
        return "removed"
    return "unknown"


def membership(*, source: Source, repo: str, pr: int, head: str, tree: str,
               verified: Inventory | None, current_lease: bool,
               paused_or_waiting: bool) -> Literal["hold", "defer", "stale", "review"]:
    if not current_lease or paused_or_waiting:
        return "hold"
    if not repo or not source.task_id or min(pr, source.pr) <= 0:
        return "defer"
    if not all(SHA.fullmatch(value) for value in (head, tree, source.sha)):
        return "defer"
    if source.pr == pr:
        return "review" if source.sha == head else "stale"
    if verified is None or (verified.repo, verified.pr, verified.head, verified.tree) != (repo, pr, head, tree):
        return "defer"
    matches = [item for item in verified.sources if item.task_id == source.task_id and item.pr == source.pr]
    if len(matches) > 1 or any(not SHA.fullmatch(item.sha) for item in matches):
        return "defer"
    return "review" if matches == [source] else "stale"
