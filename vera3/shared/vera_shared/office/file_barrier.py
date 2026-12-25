"""One rule for every way a card gets a holder: nobody starts over files that another holder changes now.

Each path that writes a lease calls `enter` first in its transaction and `refusal` before the lease
(docs/office-batches.md lists them). The switch is the one of the batches: off, shadow or on."""
from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.batches import BatchMode, Card, batch_mode, collide
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.files_in_work import in_work
from vera_shared.room.personal import is_personal
from vera_shared.room.privacy import may_name
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
LOCK_KEY = 7_365_020_402
Via = Literal["claim", "next", "offer", "handoff", "move"]


@dataclass(frozen=True)
class Taker:
    """Who asks for the card. One session leads its cards in turn, so its own files are free for it."""
    agent: str
    instance_id: str | None = None
    session: str | None = None

    def holds(self, row: Any) -> bool:
        if row.lease_holder != self.agent:
            return False
        if self.instance_id or row.holder_instance:
            return row.holder_instance == self.instance_id
        return self.session is not None and row.holder_session == self.session

    def shares_with(self, row: Any) -> bool:
        """A server executor runs its cards at the same time: their files are busy for it too."""
        return self.holds(row) and not self.agent.startswith(BROKER_PREFIX)

    def may_name(self, row: Any) -> bool:
        """A server executor asks without the check of a reader, so personal cards stay unnamed for it."""
        return may_name(row) and not (is_personal(row) and self.agent.startswith(BROKER_PREFIX))


@dataclass(frozen=True)
class Work:
    """What is in work now, as the one who asks sees it."""
    held: list[Card]
    others: list[Card]
    busy: list[Card]
    running: frozenset[str]
    named: frozenset[str]

    @property
    def cards(self) -> list[Card]:
        return [*self.held, *self.others]

    @classmethod
    def of(cls, rows: Iterable[Any], taker: Taker) -> Work:
        held, others, busy = [], [], []
        rows = list(rows)
        for row in rows:
            card = Card.of(row)
            (held if taker.holds(row) else others).append(card)
            if not taker.shares_with(row):
                busy.append(card)
        return cls(held, others, busy, frozenset(row.task_id for row in rows if row.running),
                   frozenset(row.task_id for row in rows if taker.may_name(row)))

    def holder(self, card: Card) -> Card | None:
        """The card in work that keeps the files of this one, a card that may be named first."""
        found = [other for other in self.busy if other.task_id != card.task_id and collide(card, other)]
        return min(found, key=lambda other: (other.task_id not in self.named, other.queue_key), default=None)

    def unknown(self, card: Card) -> int:
        """How many cards of the project are in work without files. Nobody can tell if they collide."""
        return sum(other.project == card.project and not other.names_files
                   for other in self.busy if other.task_id != card.task_id)


async def enter(s: AsyncSession, mode: BatchMode | None = None) -> None:
    """First thing in the transaction: whoever waits here holds no other lock, so there is no deadlock.
    The next one already sees the lease of the one before."""
    if (mode or batch_mode()) == "on" and s.get_bind().dialect.name == "postgresql":
        await s.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})


async def enter_now(s: AsyncSession) -> bool:
    """For a transaction that already holds a row: it takes the lock only when nobody has it, and never waits.
    False: let the row go, call `enter` and lock the row again."""
    if batch_mode() != "on" or s.get_bind().dialect.name != "postgresql":
        return True
    return bool(await s.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": LOCK_KEY}))


async def refusal(s: AsyncSession, row: RoomTaskRow, taker: Taker, *, via: Via, card: Card | None = None,
                  work: Work | None = None, mode: BatchMode | None = None) -> str | None:
    """Why the card may not get this holder now. card: the card as it will be, if the call changes it.

    A renewal of a live lease does not come here. The card itself never stands in its own way."""
    mode = mode or batch_mode()
    if mode == "off":
        return None
    changed, card = card is not None, card or Card.of(row)
    if mode == "on":
        return _judge(card, work or await _work(s, row.room, card, taker), via, "refused", changed)
    await s.flush()  # an error of the caller's own rows belongs to the caller
    try:
        async with s.begin_nested():  # a failed look must not break the transaction of the lease
            _judge(card, await _work(s, row.room, card, taker), via, "would refuse", changed)
    except Exception as exc:
        log.warning("file barrier failed: %s", type(exc).__name__)
    return None


async def _work(s: AsyncSession, room: str, card: Card, taker: Taker) -> Work:
    if card.project is None:
        return Work.of((), taker)
    return Work.of(await in_work(s, room, utc_naive_now(), card.project), taker)


def _judge(card: Card, work: Work, via: Via, verdict: str, changed: bool) -> str | None:
    if card.task_id in work.running and not changed:
        return None  # its broker run already changes these files, the new holder only finishes it
    holder, unknown = work.holder(card), work.unknown(card)
    if holder is None:
        if not card.names_files or unknown:
            log.info("file barrier unknown: via=%s card=%s files=%s in_work_without_files=%d",
                     via, _public(card), "named" if card.names_files else "unknown", unknown)
        return None
    log.info("file barrier %s: via=%s card=%s holder=%s in_work_without_files=%d",
             verdict, via, _public(card), _public(holder), unknown)
    who = f"карточка {holder.task_id}" if holder.task_id in work.named else "другая карточка"
    more = f" Ещё у {unknown} карточек в работе файлы не указаны." if unknown else ""
    if not card.names_files:
        return (f"files_busy: у этой карточки не указаны файлы, а {who} без файлов уже в работе. Такие карточки "
                "проекта ведутся по одной. Назовите файлы в paths при захвате или дождитесь очереди.")
    return (f"files_busy: файлы этой карточки сейчас меняет {who}. Приоритет очередь не обходит: "
            f"карточку можно взять, когда та освободится или её срок выйдет.{more}")


def _public(card: Card) -> str:
    """No area: personal, from Jira or of a project without self-pickup. The log does not name them."""
    return card.task_id if card.area else "hidden"
