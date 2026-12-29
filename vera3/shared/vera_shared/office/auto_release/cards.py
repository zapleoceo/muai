"""Карточки выпуска: кого взять, что записать, как закрыть или вернуть. GitHub здесь не спрашивают."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.auto_release import NAME
from vera_shared.office.auto_release.config import Rule, rule_for
from vera_shared.office.auto_release.words import RETURN, owner_text
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.room import qa, qa_release
from vera_shared.room.messages import add_message
from vera_shared.room.review_guard import verification_after
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import clear_holder_wait
from vera_shared.room.task_lifecycle import release_held
from vera_shared.room.task_status import HELD_STATUSES, IN_PROGRESS
from vera_shared.room.task_store import _locked
from vera_shared.room.transitions import By, give_lease, move
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)

ACTION = "auto_release"
#: Пульт перезапускается дольше такта; карточка не должна уйти в очередь посреди выкладки
LEASE = timedelta(hours=4)
CHECKPOINT = timedelta(minutes=45)
FULL_CI, REFUSED, MERGING, MERGED = "full_ci", "refused", "merging", "merged"


@dataclass(frozen=True)
class Step:
    name: str
    at: datetime
    data: dict[str, Any]


@dataclass(frozen=True)
class Card:
    task_id: str
    revision: int
    priority: int
    ours: bool
    repo: str
    pr: int
    sha: str
    steps: tuple[Step, ...] = ()

    def last(self, name: str) -> Step | None:
        return next((step for step in reversed(self.steps) if step.name == name), None)


@dataclass(frozen=True)
class Release:
    """Один PR на одном SHA и все карточки, которые он закрывает."""
    rule: Rule
    pr: int
    sha: str
    cards: tuple[Card, ...] = field(default_factory=tuple)

    @property
    def ours(self) -> tuple[Card, ...]:
        return tuple(card for card in self.cards if card.ours)

    @property
    def started(self) -> bool:
        """Слияние уже просили: этот PR ведут первым, пока выкладка не кончится."""
        return any(card.last(MERGING) for card in self.ours)

    @property
    def order(self) -> tuple[bool, bool, int, int]:
        return (not self.started, not self.ours, min(c.priority for c in self.cards),
                min(c.revision for c in self.cards))

    def step(self, name: str) -> Step | None:
        found = [step for card in self.ours if (step := card.last(name))]
        return max(found, key=lambda step: step.at, default=None)

    def count(self, name: str) -> int:
        return max((sum(step.name == name for step in card.steps) for card in self.ours), default=0)


async def _steps(s: AsyncSession, room: str, revisions: dict[str, int]) -> dict[str, tuple[Step, ...]]:
    found: dict[str, list[Step]] = {}
    for event in await s.scalars(select(Event).where(
            Event.room == room, Event.task_id.in_(revisions), Event.kind == "metadata_updated", Event.agent == NAME,
            Event.data["action"].as_string() == ACTION).order_by(Event.id)):
        if event.data["revision"] == revisions[event.task_id]:
            found.setdefault(event.task_id, []).append(Step(event.data["step"], event.at, event.data))
    return {task_id: tuple(steps) for task_id, steps in found.items()}


async def releases() -> list[Release]:
    """Принятые ОТК PR включённых репозиториев, по порядку выпуска."""
    room = ACCESS_ROOM
    async with get_session() as s:
        latest = select(func.max(Event.id)).where(Event.room == room, Event.kind.in_(qa.KINDS)).group_by(Event.task_id)
        rows = (await s.execute(select(Event, Task).join(
            Task, (Task.room == Event.room) & (Task.task_id == Event.task_id)).where(
            Event.id.in_(latest), Event.kind == "qa_passed", Task.status.in_(HELD_STATUSES),
            Task.lease_holder.is_not(None), ~verification_after(Event.id, Event.room, Event.task_id)))).all()
        passed = [(event, row) for event, row in rows if rule_for(event.data["repo"], event.data["pr"])]
        steps = await _steps(s, room, {row.task_id: event.id for event, row in passed})
        groups: dict[tuple[str, int, str], list[Card]] = {}
        for event, row in passed:
            data = event.data
            groups.setdefault((data["repo"], data["pr"], data["sha"]), []).append(Card(
                row.task_id, event.id, row.priority if row.priority is not None else 2, row.lease_holder == NAME,
                data["repo"], data["pr"], data["sha"], steps.get(row.task_id, ())))
    found = [Release(rule, pr, sha, tuple(cards)) for (repo, pr, sha), cards in groups.items()
             if (rule := rule_for(repo, pr))]
    return sorted(found, key=lambda release: release.order)


@asynccontextmanager
async def held(card: Card, *, ours: bool = True) -> AsyncIterator[tuple[AsyncSession, Task, Event]]:
    """Карточка под блокировкой с тем же заключением. Пауза, вопрос и передача останавливают выпуск: TaskBusy."""
    async with get_session() as s:
        row = await _locked(s, ACCESS_ROOM, card.task_id)
        event = await qa.latest(s, row) if row else None
        if (row is None or event is None or event.id != card.revision or event.kind != "qa_passed"
                or row.status not in HELD_STATUSES or not row.lease_holder or (row.lease_holder == NAME) is not ours):
            raise TaskBusy(f"карточка {card.task_id} изменилась")
        await qa._guard(s, row)
        if await attestation_for(s, row.room, row.task_id):
            raise TaskBusy(f"карточку {card.task_id} закрывает подтверждение владельца")
        yield s, row, event


def _report(row: Task, text: str, now: datetime) -> None:
    row.last_progress_at, row.last_progress_text = now, text
    row.next_checkpoint_at, row.updated_at = now + CHECKPOINT, now


async def lease(s: AsyncSession, row: Task, text: str) -> None:
    """Аренда переходит серверу: ноутбук прежнего держателя больше не нужен. Строку заблокировал вызывающий."""
    now, before = utc_naive_now(), (row.lease_holder, row.holder_instance)
    clear_holder_wait(row)
    move(row, IN_PROGRESS, by=By.HOLDER)
    give_lease(row, NAME, until=now + LEASE, session=None, account=None, instance=None, epoch=None)
    _report(row, text, now)
    await record_event(s, room=row.room, task_id=row.task_id, kind="claimed", agent=NAME, source_kind=SERVICE,
                       fencing_token=row.fencing_token, text=text,
                       data={"via": ACTION, "from": before[0], "from_instance": before[1]})


async def take(card: Card) -> bool:
    try:
        async with held(card, ours=False) as (s, row, event):
            await qa_release.require_review(s, row)
            holder = row.lease_holder
            text = f"Выпуск PR #{card.pr} ведёт сервер"
            await lease(s, row, text)
            await add_message(s, room=row.room, task_id=row.task_id, message_id=f"auto-release-{event.id}",
                              from_agent=NAME, to_agent=holder, status="info",
                              body=f"{text}: слияние, выкладка и закрытие карточки. Сам не сливай. "
                                   "Не получится, карточка вернётся в очередь с причиной.")
            return True
    except TaskBusy as exc:
        log.info("release of %s waits: %s", card.task_id, exc)
        return False


async def note(cards: Iterable[Card], step: str, text: str, **data: Any) -> None:
    """Шаг записан у всех карточек сразу: после перезапуска выпуск продолжится с него."""
    async with get_session() as s:
        for card in sorted(cards, key=lambda c: c.task_id):
            row = await _locked(s, ACCESS_ROOM, card.task_id)
            if row is None or row.lease_holder != NAME:
                raise TaskBusy(f"карточка {card.task_id} изменилась")
            if step == MERGING:  # последняя проверка перед слиянием, той же транзакцией
                event = await qa.latest(s, row)
                if event is None or event.id != card.revision:
                    raise TaskBusy(f"карточка {card.task_id} изменилась")
                await qa._guard(s, row)
            now = utc_naive_now()
            _report(row, text, now)
            row.lease_until = now + LEASE
            await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", agent=NAME, at=now,
                               source_kind=SERVICE, fencing_token=row.fencing_token, text=text,
                               data={"action": ACTION, "step": step, "revision": card.revision,
                                     "repo": card.repo, "pr": card.pr, "sha": card.sha, **data})


async def renew(cards: Iterable[Card]) -> None:
    async with get_session() as s:
        for card in sorted(cards, key=lambda c: c.task_id):
            row = await _locked(s, ACCESS_ROOM, card.task_id)
            if row is not None and row.lease_holder == NAME:
                row.lease_until = utc_naive_now() + LEASE


async def finish(card: Card, *, merge: str, deploy: int, link: str, pull_body: str | None) -> bool:
    """Выкладка подтверждена: записать её и закрыть карточку. False: закрыть пока нельзя, повторит следующий такт."""
    try:
        async with held(card) as (s, row, event):
            text = f"Слито {merge}, выкладка подтверждена: {link}"
            await record_event(s, room=row.room, task_id=row.task_id, kind="qa_deployed", agent=NAME,
                               source_kind=SERVICE, fencing_token=row.fencing_token, text=text,
                               data={**event.data, "merge": merge, "deploy": deploy})
            said, rest = await owner_text(s, row, pull_body)
            if rest:
                await release_held(s, row, status="blocked", note=f"{text}. Карточка не закрыта, осталось: {rest}")
            else:
                await release_held(s, row, status="done", note=text, owner_result=said)
            return True
    except TaskBusy as exc:
        log.warning("release of %s is out, the card stays: %s", card.task_id, exc)
        return False


async def give_back(card: Card, reason: str) -> bool:
    """Карточка снова в очереди. Отказ технический: код не осуждён, тот же SHA можно сдать ещё раз."""
    try:
        async with held(card) as (s, row, event):
            await record_event(s, room=row.room, task_id=row.task_id, kind="qa_rejected", agent=NAME,
                               source_kind=SERVICE, fencing_token=row.fencing_token, text=f"Выпуск не прошёл. {reason}",
                               data={k: v for k, v in event.data.items() if k != "review"})
            await _return(s, row, f"{RETURN} {reason}")
            return True
    except TaskBusy as exc:
        log.warning("card %s is not returned: %s", card.task_id, exc)
        return False


async def _return(s: AsyncSession, row: Task, text: str) -> None:
    """Возврат в очередь и сообщение тому, кто карточку вёл. Серверный исполнитель берёт её из очереди сам."""
    room, task_id = row.room, row.task_id
    taken = await s.scalar(select(Event).where(
        Event.room == room, Event.task_id == task_id, Event.kind == "claimed", Event.agent == NAME,
        Event.fencing_token == row.fencing_token).order_by(Event.id.desc()).limit(1))
    before = (taken.data or {}).get("from") if taken else None
    fence = row.fencing_token
    await release_held(s, row, status="open", note=text[:4000], keep_wait=False)
    if before and not before.startswith(BROKER_PREFIX):
        await add_message(s, room=room, task_id=task_id, message_id=f"auto-release-back-{task_id[:80]}-{fence}",
                          from_agent=NAME, to_agent=before, status="request", body=text)
