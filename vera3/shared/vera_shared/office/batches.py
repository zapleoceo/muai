"""Which ready cards go together (docs/office-batches.md). Pure: no database, no clock.

A batch is a view of the queue. It changes the order in which executors are offered cards and
holds back a card whose files are in work elsewhere. The cards themselves stay as they are."""
from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from itertools import combinations
from typing import Any, Literal

from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.personal import is_personal

BatchMode = Literal["off", "shadow", "on"]
ENV = "OFFICE_PM_BATCHES"
#: dependencies and links join up to this many cards. Shared files join any number.
MAX_LINKED = 6
URGENT = 0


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
            or any(isinstance(ref, dict) and ref.get("kind") == "jira" for ref in row.refs or ())):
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


def _linked(one: Card, two: Card) -> bool:
    return one.area is not None and one.area == two.area and bool(one.links & two.links)


def group(cards: Iterable[Card]) -> list[list[Card]]:
    """Batches in the order of their most urgent card, cards inside in the order of the queue."""
    ordered = sorted(cards, key=lambda card: card.queue_key)
    batch = {card.task_id: [card] for card in ordered}
    for related, limit in ((share_files, len(ordered)), (_linked, MAX_LINKED)):
        for one, two in combinations(ordered, 2):
            left, right = batch[one.task_id], batch[two.task_id]
            if left is not right and len(left) + len(right) <= limit and related(one, two):
                left.extend(right)
                batch.update({card.task_id: left for card in right})
    unique = {id(cards): sorted(cards, key=lambda card: card.queue_key) for cards in batch.values()}
    return sorted(unique.values(), key=lambda cards: cards[0].queue_key)


@dataclass(frozen=True)
class Plan:
    order: tuple[str, ...] = ()
    #: the batch of these cards is in work by another executor: offered only when nothing else is left
    taken: frozenset[str] = frozenset()
    #: files of these cards are in work right now
    withheld: frozenset[str] = frozenset()
    batches: tuple[tuple[str, ...], ...] = ()


def waits_for_files(card: Card, busy: Iterable[Card]) -> bool:
    """An urgent card waits for files only behind another urgent one: grouping never delays a P0."""
    return any(share_files(card, other) and (card.priority != URGENT or other.priority == URGENT)
               for other in busy)


def arrange(ready: Iterable[Card], *, held: Iterable[Card] = (), finished: Iterable[Card] = (),
            others: Iterable[Card] = (), parallel: bool = False) -> Plan:
    """The queue as one executor should see it: urgent cards, its own batch, free batches, taken ones.

    held and finished: its own cards. others: cards held by the rest.
    parallel: it works on its own cards at the same time, so their files are busy for it too."""
    ready, held, finished, others = list(ready), list(held), list(finished), list(others)
    held_ids, done_ids, other_ids = ({card.task_id for card in cards} for cards in (held, finished, others))
    waiting = {card.task_id for card in ready}
    order, taken, batches = [], set(), []
    for rank, cards in enumerate(group([*ready, *held, *finished, *others])):
        ids = {card.task_id for card in cards}
        place = 0 if ids & held_ids else 2 if ids & other_ids else 0 if ids & done_ids else 1
        members = [card for card in cards if card.task_id in waiting]
        if place == 2:
            taken |= {card.task_id for card in members}
        if members:
            batches.append((members[0].queue_key, tuple(card.task_id for card in members)))
        order += [((card.priority != URGENT, place, members[0].queue_key, rank, card.queue_key), card)
                  for card in members]
    busy = [*others, *held] if parallel else others
    withheld = {card.task_id for card in ready if waits_for_files(card, busy)}
    return Plan(tuple(card.task_id for _, card in sorted(order, key=lambda item: item[0])
                      if card.task_id not in withheld),
                frozenset(taken), frozenset(withheld),
                tuple(ids for _, ids in sorted(batches)))
