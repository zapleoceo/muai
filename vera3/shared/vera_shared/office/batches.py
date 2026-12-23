"""Which ready cards go together (docs/office-batches.md). Pure: no database, no clock.

A batch is the cards related to one that an executor holds or has just finished. It changes the order
in which cards are offered and holds back a card whose files are in work. The cards stay as they are."""
from __future__ import annotations

import os
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.personal import is_personal
from vera_shared.room.stall_scope import jira_tracked

BatchMode = Literal["off", "shadow", "on"]
ENV = "OFFICE_PM_BATCHES"
URGENT = 0
#: places in the order of one executor
OWN, FREE, TAKEN = range(3)


def batch_mode() -> BatchMode:
    """Anything unknown is off: a typo must not stop the queue or switch the rule on."""
    value = (os.environ.get(ENV) or "").strip().lower()
    return value if value in ("shadow", "on") else "off"  # type: ignore[return-value]


def clean_path(path: Any) -> str:
    """`./a/b/`, `a\\b` and `a/b/**` name the same place. An empty result says nothing about files."""
    parts = []
    for part in str(path).strip().replace("\\", "/").split("/"):
        if "*" in part:
            break
        if part not in ("", "."):
            parts.append(part)
    return "/".join(parts)


def _area(row: Any) -> str | None:
    """Cards of one access area may share a batch. None: the card always stays alone."""
    if (not is_self_pickup(row.project) or is_personal(row) or is_jira_only(row.project, row.task_id)
            or jira_tracked(row.task_id, row.refs)):
        return None
    return project_key_or_none(row.project)


@dataclass(frozen=True)
class Card:
    task_id: str
    area: str | None
    priority: int
    created_at: datetime
    files: frozenset[str] = frozenset()
    links: frozenset[str] = frozenset()

    @classmethod
    def of(cls, row: Any) -> Card:
        """The same url (a PR, an issue, a page) in two cards means one common result."""
        urls = {f"url:{ref['ref'].rstrip('/')}" for ref in row.refs or ()
                if isinstance(ref, dict) and ref.get("kind") == "url" and ref.get("ref")}
        cards = {f"card:{key}" for key in (row.task_id, *(row.depends_on or ()))}
        return cls(row.task_id, _area(row), row.priority, row.created_at,
                   frozenset(filter(None, map(clean_path, row.paths or ()))), frozenset(urls | cards))

    @property
    def queue_key(self) -> tuple[int, datetime, str]:
        return self.priority, self.created_at, self.task_id


def share_files(one: Card, two: Card) -> bool:
    if one.area is None or one.area != two.area:
        return False
    return any(a == b or a.startswith(b + "/") or b.startswith(a + "/")
               for a in one.files for b in two.files)


def related(one: Card, two: Card) -> bool:
    return one.area is not None and one.area == two.area and (
        bool(one.links & two.links) or share_files(one, two))


def waits_for_files(card: Card, busy: Iterable[Card]) -> bool:
    """An urgent card waits for files only behind another urgent one: grouping never delays a P0."""
    return any(share_files(card, other) and (card.priority != URGENT or other.priority == URGENT)
               for other in busy)


def ahead(card: Card, queue: Iterable[Card], in_work: Collection[Card]) -> Iterator[Card]:
    """Cards of the queue that wait for files of `in_work`, stand before this one and want its files too.

    Without them a stream of small cards would keep the files of a large one busy for ever."""
    return (other for other in queue if other.queue_key < card.queue_key
            and waits_for_files(card, (other,)) and waits_for_files(other, in_work))


def place(card: Card, *, held: Iterable[Card] = (), finished: Iterable[Card] = (),
          others: Iterable[Card] = ()) -> int:
    """held and finished: cards of the executor who asks. others: cards in work by the rest."""
    if any(related(card, other) for other in held):
        return OWN
    if any(related(card, other) for other in others):
        return TAKEN
    return OWN if any(related(card, other) for other in finished) else FREE
