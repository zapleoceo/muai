"""Which ready cards go together (docs/office-batches.md). Pure: no database, no clock.

A batch is the cards related to one that an executor holds or has just finished. It changes the order
in which cards are offered and holds back a card whose files are in work. The cards stay as they are."""
from __future__ import annotations

import os
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from vera_shared.office.dispatch.canary import accepts_offers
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


def clean_files(paths: Iterable[Any] | None) -> frozenset[str]:
    return frozenset(filter(None, map(clean_path, paths or ())))


def _area(row: Any, files: Collection[str]) -> str | None:
    """Cards of one access area may share a batch. None: the card always stays alone.
    Cards of a project are either taken by the sessions themselves or offered to them. An offered card
    that names no files is left alone: often it is not about code, and a common queue would stop it for nothing."""
    common = is_self_pickup(row.project) or files and accepts_offers(row.project)
    if (not common or is_personal(row) or is_jira_only(row.project, row.task_id)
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
    project: str | None = None  # files collide inside one project, whoever may see the card
    parked: bool = False  # held, but the holder only waits for something: known of cards in work alone

    @classmethod
    def of(cls, row: Any) -> Card:
        """The same url (a PR, an issue, a page) in two cards means one common result."""
        urls = {f"url:{ref['ref'].rstrip('/')}" for ref in row.refs or ()
                if isinstance(ref, dict) and ref.get("kind") == "url" and isinstance(ref.get("ref"), str)}
        cards = {f"card:{key}" for key in (row.task_id, *(row.depends_on or ()))}
        files = clean_files(row.paths)
        return cls(row.task_id, _area(row, files), row.priority, row.created_at,
                   files, frozenset(urls | cards), project_key_or_none(row.project))

    @property
    def queue_key(self) -> tuple[int, datetime, str]:
        return self.priority, self.created_at, self.task_id

    @property
    def names_files(self) -> bool:
        return bool(self.project and self.files)

    @property
    def in_unknown_group(self) -> bool:
        """Nobody said what the card changes. Only where cards are taken by themselves, so not personal or Jira ones.
        A card whose holder waits stops nobody: a guess about its files is no reason to stand still for days."""
        return self.area is not None and not self.files and not self.parked

    @property
    def may_wait(self) -> bool:
        return self.names_files or self.in_unknown_group


def _inside(path: str, place: str) -> bool:
    return path == place or path.startswith(place + "/")


def share_files(one: Card, two: Card) -> bool:
    """Two writers of one file are two writers even if one card is personal or lives in Jira."""
    if one.project is None or one.project != two.project:
        return False
    return any(_inside(a, b) or _inside(b, a) for a in one.files for b in two.files)


def collide(one: Card, two: Card) -> bool:
    """Two executors must not lead these at the same time. Cards without files form one queue in their area,
    cards that name files neither wait for that queue nor stop it."""
    return share_files(one, two) or one.in_unknown_group and two.in_unknown_group and one.area == two.area


def one_after_another(one: Card, two: Card) -> bool:
    """Even one session must not do these two at the same time. Files nobody named may be the same files."""
    return one.project == two.project and (not (one.names_files and two.names_files) or share_files(one, two))


def new_files(files: Iterable[str], known: Collection[str]) -> frozenset[str]:
    return frozenset(path for path in files if not any(_inside(path, old) for old in known))


def related(one: Card, two: Card) -> bool:
    return one.area is not None and one.area == two.area and (
        bool(one.links & two.links) or share_files(one, two))


def bonds(card: Card, others: Iterable[Card]) -> list[str]:
    """In words for the executor: what binds this card to the others of its batch."""
    found: list[str] = []
    for other in others:
        for link in sorted(card.links & other.links):
            kind, _, name = link.partition(":")
            if kind == "url":
                found.append(f"общая ссылка {name}")
            elif name == card.task_id:
                found.append(f"от неё зависит {other.task_id}")
            else:
                found.append(f"зависит от {name}" if name == other.task_id else f"общая зависимость {name}")
        if share_files(card, other):
            found.append(f"общие файлы с {other.task_id}")
    return list(dict.fromkeys(found))


def waits_for_files(card: Card, busy: Iterable[Card]) -> bool:
    """Priority gives a place in the queue, never a second writer: a P0 waits like any other card."""
    return any(collide(card, other) for other in busy)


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
