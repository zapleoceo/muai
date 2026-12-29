"""One rule for every way a card gets a holder: the queue, an offer and a server executor pass over a card whose files
another holder changes now. A session that names the card itself takes it, and the card says who shares its files
(decision of the owner, 29.12).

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
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
LOCK_KEY = 7_365_020_402
Via = Literal["claim", "next", "offer", "handoff", "move"]
#: a session has named the card itself, nobody has chosen it for the session
_NAMED = ("claim", "handoff", "move")
SHARED = "files_shared"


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
    personal: frozenset[str] = frozenset()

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
                   frozenset(row.task_id for row in rows if taker.may_name(row)),
                   frozenset(row.task_id for row in rows if is_personal(row)))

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


@dataclass(frozen=True)
class Verdict:
    """refusal: the card stays where it is. note: the card is given, and this is what its holder has to know."""
    refusal: str | None = None
    note: str | None = None


async def refusal(s: AsyncSession, row: RoomTaskRow, taker: Taker, *, via: Via, card: Card | None = None,
                  work: Work | None = None, mode: BatchMode | None = None) -> str | None:
    """Why the card may not get this holder now. A note goes only to the journal of the card."""
    return (await verdict(s, row, taker, via=via, card=card, work=work, mode=mode)).refusal


async def verdict(s: AsyncSession, row: RoomTaskRow, taker: Taker, *, via: Via, card: Card | None = None,
                  work: Work | None = None, mode: BatchMode | None = None) -> Verdict:
    """card: the card as it will be, if the call changes it.

    A renewal of a live lease does not come here. The card itself never stands in its own way."""
    mode = mode or batch_mode()
    if mode == "off":
        return Verdict()
    changed, card = card is not None, card or Card.of(row)
    if mode == "on":
        work = work or await _work(s, row.room, card, taker)
        given = via in _NAMED and not taker.agent.startswith(BROKER_PREFIX)
        holder = _judge(card, work, via, "noted" if given else "refused", changed)
        if holder is None:
            return Verdict()
        if not given:
            return Verdict(refusal=_refused(card, holder, work))
        # the journal is read by those who may not know of a personal card
        await record_event(
            s, room=row.room, task_id=row.task_id, kind="watchdog_action", agent=taker.agent, session=taker.session,
            source_kind=SERVICE, text=_shared(card, holder, holder.task_id not in work.personal), data={"action": SHARED})
        return Verdict(note=_shared(card, holder, holder.task_id in work.named))
    await s.flush()  # an error of the caller's own rows belongs to the caller
    try:
        async with s.begin_nested():  # a failed look must not break the transaction of the lease
            _judge(card, await _work(s, row.room, card, taker), via, "would refuse", changed)
    except Exception as exc:
        log.warning("file barrier failed: %s", type(exc).__name__)
    return Verdict()


async def _work(s: AsyncSession, room: str, card: Card, taker: Taker) -> Work:
    if card.project is None:
        return Work.of((), taker)
    return Work.of(await in_work(s, room, utc_naive_now(), card.project), taker)


def _judge(card: Card, work: Work, via: Via, outcome: str, changed: bool) -> Card | None:
    """The card in work that keeps the files."""
    if card.task_id in work.running and not changed:
        return None  # its broker run already changes these files, the new holder only finishes it
    holder, unknown = work.holder(card), work.unknown(card)
    if holder is None:
        if not card.names_files or unknown:
            log.info("file barrier unknown: via=%s card=%s files=%s in_work_without_files=%d",
                     via, _public(card), "named" if card.names_files else "unknown", unknown)
        return None
    log.info("file barrier %s: via=%s card=%s holder=%s in_work_without_files=%d",
             outcome, via, _public(card), _public(holder), unknown)
    return holder


def _who(holder: Card, named: bool) -> str:
    return f"карточка {holder.task_id}" if named else "другая карточка"


def _shared(card: Card, holder: Card, named: bool) -> str:
    who = _who(holder, named)
    if not card.names_files:
        return f"У этой карточки не указаны файлы, а {who} без файлов уже в работе. Назовите файлы в paths и согласуйте правки."
    return f"Те же файлы сейчас меняет {who}. Согласуйте правки с её исполнителем."


def _refused(card: Card, holder: Card, work: Work) -> str:
    who, unknown = _who(holder, holder.task_id in work.named), work.unknown(card)
    more = f" Ещё у {unknown} карточек в работе файлы не указаны." if unknown else ""
    if not card.names_files:
        return (f"files_busy: у этой карточки не указаны файлы, а {who} без файлов уже в работе. Такие карточки "
                "проекта ведутся по одной. Назовите файлы в paths при захвате или дождитесь очереди.")
    return (f"files_busy: файлы этой карточки сейчас меняет {who}. Приоритет очередь не обходит: "
            f"карточку можно взять, когда та освободится или её срок выйдет.{more}")


def _public(card: Card) -> str:
    """No area: personal, from Jira or of a project without self-pickup. The log does not name them."""
    return card.task_id if card.area else "hidden"
