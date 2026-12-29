"""Карточки выпуска: кого взять, что записать, как закрыть или вернуть. GitHub здесь не спрашивают."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.auto_release import ACTION, DEPLOYED, NAME
from vera_shared.office.auto_release.config import Pull, Rule, known, pull_of, rule_for
from vera_shared.office.auto_release.words import RETURN, owner_text
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.room import qa, qa_batch, qa_inventory, qa_probe
from vera_shared.room.messages import add_message
from vera_shared.room.personal import is_personal
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import clear_holder_wait
from vera_shared.room.task_lifecycle import release_held
from vera_shared.room.task_status import HELD_STATUSES, IN_PROGRESS, OPEN
from vera_shared.room.task_store import _locked
from vera_shared.room.transitions import By, give_lease, move
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)

#: Пульт перезапускается дольше такта; карточка не должна уйти в очередь посреди выкладки
LEASE = timedelta(hours=4)
CHECKPOINT = timedelta(minutes=45)
CI, REFUSED, MERGING, MERGED = "ci", "refused", "merging", "merged"
RETRY, RETRY_AFTER, REVERT, REVERT_CI, UNDOING = "retry", "retry_after", "revert", "revert_ci", "undoing"
#: шаг пишется прямо перед действием в GitHub: пауза, вопрос или передача карточки его останавливают
ACTS = (MERGING, RETRY, RETRY_AFTER, REVERT, UNDOING)
#: сдачу отменяет взятие, возврат, пауза или новая работа; запись о ходе работы её не отменяет
_NEWS = ("review", "claimed", "handoff_accept", "resumed", "unblocked", "blocked", "paused", "released", "recovered")


def handed_pull(row: Task) -> Pull | None:
    """Последняя ссылка на PR в refs карточки: её добавляют при сдаче, прежние PR стоят раньше."""
    urls = [str(ref.get("ref") or ref.get("url") or "") for ref in row.refs or () if isinstance(ref, dict)]
    pulls = [url for url in urls if known(url)]
    return pull_of(pulls[-1]) if pulls and not is_personal(row) else None


@dataclass(frozen=True)
class Step:
    name: str
    at: datetime
    data: dict[str, Any]


@dataclass(frozen=True)
class Card:
    task_id: str
    fence: int
    priority: int
    ours: bool
    repo: str
    pr: int
    steps: tuple[Step, ...] = ()

    def last(self, name: str) -> Step | None:
        return next((step for step in reversed(self.steps) if step.name == name), None)


@dataclass(frozen=True)
class Release:
    """Один PR и все карточки, которые он закрывает."""
    rule: Rule
    pr: int
    cards: tuple[Card, ...] = field(default_factory=tuple)

    @property
    def ours(self) -> tuple[Card, ...]:
        return tuple(card for card in self.cards if card.ours)

    def step(self, name: str) -> Step | None:
        found = [step for card in self.ours if (step := card.last(name))]
        return max(found, key=lambda step: step.at, default=None)

    def count(self, name: str) -> int:
        return max((sum(step.name == name for step in card.steps) for card in self.ours), default=0)


async def _taken(s: AsyncSession, room: str) -> list[tuple[Task, Pull, tuple[Step, ...]]]:
    """Карточки сервера: PR записан при взятии, шаги считаются от него же."""
    rows = (await s.execute(select(Task, Event).join(Event, and_(
        Event.room == Task.room, Event.task_id == Task.task_id, Event.fencing_token == Task.fencing_token,
        Event.agent == NAME, Event.kind.in_(("claimed", "metadata_updated")))).where(
        Task.room == room, Task.lease_holder == NAME, Task.status.in_(HELD_STATUSES)).order_by(Event.id))).all()
    pulls: dict[str, tuple[Task, Pull]] = {}
    steps: dict[str, list[Step]] = {}
    for row, event in rows:
        data = event.data or {}
        if event.kind == "claimed" and data.get("via") == ACTION:
            pulls[row.task_id] = row, (data["repo"], data["pr"])
        elif data.get("action") == ACTION:
            steps.setdefault(row.task_id, []).append(Step(data["step"], event.at, data))
    return [(row, pull, tuple(steps.get(task_id, ()))) for task_id, (row, pull) in pulls.items()]


def _handed(room: str) -> Any:
    """Карточки, которые исполнитель сдал: последнее решающее событие review."""
    last = select(func.max(Event.id)).where(Event.room == room, Event.kind.in_(_NEWS)).group_by(Event.task_id)
    return select(Task).join(Event, and_(Event.room == Task.room, Event.task_id == Task.task_id)).where(
        Event.id.in_(last), Event.kind == "review", Task.room == room,
        or_(and_(Task.status.in_(HELD_STATUSES), Task.lease_holder.is_not(None), Task.lease_holder != NAME),
            and_(Task.status == OPEN, Task.lease_holder.is_(None))))  # аренда кончилась, сдача осталась


async def releases() -> list[Release]:
    """Сданные PR включённых репозиториев, срочные первыми."""
    async with get_session() as s:
        found = await _taken(s, ACCESS_ROOM)
        found += [(row, pull, ()) for row in await s.scalars(_handed(ACCESS_ROOM)) if (pull := handed_pull(row))]
        groups: dict[Pull, list[Card]] = {}
        for row, pull, steps in found:
            groups.setdefault(pull, []).append(Card(
                row.task_id, row.fencing_token, row.priority if row.priority is not None else 2,
                row.lease_holder == NAME, *pull, steps))
    ready = [Release(rule, pr, tuple(cards)) for (repo, pr), cards in groups.items() if (rule := rule_for(repo, pr))]
    return sorted(ready, key=lambda release: min(card.priority for card in release.cards))


@asynccontextmanager
async def held(card: Card) -> AsyncIterator[tuple[AsyncSession, Task]]:
    """Та же аренда карточки под блокировкой. Пауза, вопрос и передача останавливают выпуск: TaskBusy."""
    async with get_session() as s:
        row = await _locked(s, ACCESS_ROOM, card.task_id)
        if row is None or row.fencing_token != card.fence or (row.lease_holder == NAME) is not card.ours:
            raise TaskBusy(f"карточка {card.task_id} изменилась")
        await qa._guard(s, row)
        if await attestation_for(s, row.room, row.task_id):
            raise TaskBusy(f"карточку {card.task_id} закрывает подтверждение владельца")
        yield s, row


def _report(row: Task, text: str, now: datetime) -> None:
    row.last_progress_at, row.last_progress_text = now, text
    row.next_checkpoint_at, row.updated_at = now + CHECKPOINT, now


async def lease(s: AsyncSession, row: Task, pull: Pull, text: str) -> None:
    """Аренда переходит серверу: ноутбук прежнего держателя больше не нужен. Строку заблокировал вызывающий."""
    now, before = utc_naive_now(), (row.lease_holder, row.holder_instance)
    clear_holder_wait(row)
    move(row, IN_PROGRESS, by=By.HOLDER)
    give_lease(row, NAME, until=now + LEASE, session=None, account=None, instance=None, epoch=None)
    _report(row, text, now)
    await record_event(s, room=row.room, task_id=row.task_id, kind="claimed", agent=NAME, source_kind=SERVICE,
                       fencing_token=row.fencing_token, text=text,
                       data={"via": ACTION, "repo": pull[0], "pr": pull[1], "from": before[0],
                             "from_instance": before[1]})


async def _package(s: AsyncSession, row: Task, card: Card, pull: dict, delivered: str | None = None,
                   ) -> qa_inventory.Snapshot | None:
    if card.repo != "muai":
        return None
    data: dict[str, Any] = {"repo": card.repo, "pr": card.pr}
    if prior := card.last("package"):
        data["package"] = prior.data["package"]
    head = pull.get("head")
    if not isinstance(head, dict) or not qa_inventory.valid_branch(head.get("ref")):
        raise TaskBusy(qa_batch.DEFER)
    batch = qa_inventory.package_branch(head["ref"])
    proof = await qa_batch.inspect(s, row, data, batch=batch, delivered=delivered,
                                   unheld=not card.ours and row.status == OPEN and not row.lease_holder)
    if proof and (proof.head != pull["head"]["sha"] or row.waiting_decision_owner
                  or row.waiting_until and row.waiting_until > utc_naive_now()):
        raise TaskBusy(qa_batch.DEFER)
    return proof


async def _record_package(s: AsyncSession, row: Task, card: Card, proof: qa_inventory.Snapshot) -> bool:
    if not proof.included:
        await _return(s, row, f"{RETURN} {qa_batch.reason(proof)}")
        return False
    if not (prior := card.last("package")) or prior.data["package"] != proof.record():
        await _journal(s, row, card, "package", f"Состав #{card.pr} на {proof.head}: PR #{proof.source.pr}",
                       utc_naive_now(), {"package": proof.record()})
    return True


@qa_probe.outside_lock
async def current(card: Card, pull: dict) -> bool:
    """Each member can independently leave the package before merge."""
    try:
        async with held(card) as (s, row):
            proof = await _package(s, row, card, pull)
            return not proof or await _record_package(s, row, card, proof)
    except TaskBusy:
        return False


@qa_probe.outside_lock
async def take(card: Card, pull: dict) -> bool:
    try:
        async with held(card) as (s, row):
            if not await s.scalar(_handed(row.room).where(Task.task_id == row.task_id).with_only_columns(Task.task_id)) \
                    or handed_pull(row) != (card.repo, card.pr):
                raise TaskBusy("сдачу отменили")
            holder = row.lease_holder
            proof = await _package(s, row, card, pull)
            text = f"Выпуск PR #{card.pr} ведёт сервер"
            await lease(s, row, (card.repo, card.pr), text)
            if proof and not await _record_package(s, row, card, proof):
                return False
            if holder:
                await add_message(s, room=row.room, task_id=row.task_id,
                                  message_id=f"auto-release-{row.task_id[:80]}-{row.fencing_token}",
                                  from_agent=NAME, to_agent=holder, status="info",
                                  body=f"{text}: слияние, выкладка и закрытие карточки. Сам не сливай. "
                                       "Не получится, карточка вернётся в очередь с причиной.")
            return True
    except TaskBusy as exc:
        log.info("release of %s waits: %s", card.task_id, exc)
        return False


async def _journal(s: AsyncSession, row: Task, card: Card, step: str, text: str, now: datetime, data: dict) -> None:
    await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", agent=NAME, at=now,
                       source_kind=SERVICE, fencing_token=row.fencing_token, text=text,
                       data={"action": ACTION, "step": step, "repo": card.repo, "pr": card.pr, **data})


async def note(cards: Iterable[Card], step: str, text: str, **data: Any) -> None:
    """Шаг записан у всех карточек сразу: после перезапуска выпуск продолжится с него."""
    async with get_session() as s:
        for card in sorted(cards, key=lambda c: c.task_id):
            row = await _locked(s, ACCESS_ROOM, card.task_id)
            if row is None or row.lease_holder != NAME or row.fencing_token != card.fence:
                raise TaskBusy(f"карточка {card.task_id} изменилась")
            if step in ACTS:
                await qa._guard(s, row)
            now = utc_naive_now()
            _report(row, text, now)
            row.lease_until = now + LEASE
            await _journal(s, row, card, step, text, now, data)


async def renew(cards: Iterable[Card]) -> None:
    async with get_session() as s:
        for card in sorted(cards, key=lambda c: c.task_id):
            row = await _locked(s, ACCESS_ROOM, card.task_id)
            if row is not None and row.lease_holder == NAME:
                row.lease_until = utc_naive_now() + LEASE


@qa_probe.outside_lock
async def finish(card: Card, *, merge: str, said: str, pull_body: str | None, pull: dict | None = None,
                 deploy: int | None = None, deployed_sha: str | None = None) -> bool:
    """Правка вышла: записать её и закрыть карточку. False: закрыть пока нельзя, повторит следующий такт."""
    try:
        async with held(card) as (s, row):
            if card.repo == "muai" and not pull:
                raise TaskBusy(qa_batch.DEFER)
            proof = await _package(s, row, card, pull or {}, deployed_sha or merge)
            if proof and not await _record_package(s, row, card, proof):
                return False
            text = f"Слито {merge}, {said}"
            await _journal(s, row, card, DEPLOYED, text, utc_naive_now(), {"merge": merge, "deploy": deploy})
            result, rest = await owner_text(s, row, pull_body)
            if rest:
                await release_held(s, row, status="blocked", note=f"{text}. Карточка не закрыта, осталось: {rest}")
            else:
                await release_held(s, row, status="done", note=text, owner_result=result)
            return True
    except TaskBusy as exc:
        log.warning("release of %s is out, the card stays: %s", card.task_id, exc)
        return False


async def give_back(card: Card, reason: str, *, urgent: bool = False) -> bool:
    """Карточка снова в очереди с причиной. Тот же PR можно сдать ещё раз. urgent: первой и любому исполнителю."""
    try:
        async with held(card) as (s, row):
            if urgent:
                row.priority, row.auto_pickup = 0, True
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
