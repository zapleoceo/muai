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
from sqlalchemy.orm import aliased

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.auto_release import (
    ACTION,
    DEPLOYED,
    HAND_IN,
    HAND_IN_ENDS,
    NAME,
    RETURN_AUTHOR,
)
from vera_shared.office.auto_release.config import Pull, Rule, rule_for
from vera_shared.office.auto_release.pulls import deployed_pulls, pulls_of, submitted_pull
from vera_shared.office.auto_release.words import (
    ASKED,
    NEXT_STEP,
    RETURN,
    continue_after,
    owner_text,
    rest_of,
)
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.room import qa
from vera_shared.room.after_release import taken_by_server
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_awaited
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
WAITING = "waiting"
#: PR снят с выпуска с причиной, а карточка ещё ждёт другой свой PR
DROPPED = "dropped"
#: шаг пишется прямо перед действием в GitHub: пауза, вопрос или передача карточки его останавливают
ACTS = (MERGING, RETRY, RETRY_AFTER, WAITING, REVERT, UNDOING)
#: сдачу отменяет взятие, возврат, пауза или новая работа; запись о ходе работы её не отменяет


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


@dataclass
class Taken:
    """Карточка сервера: её PR в работе с шагами, снятые с причиной и вышедшие с остатком из их описания."""
    row: Task
    pulls: dict[Pull, list[Step]] = field(default_factory=dict)
    dropped: dict[Pull, str] = field(default_factory=dict)
    drop_routes: dict[Pull, str] = field(default_factory=dict)
    out: dict[Pull, str | None] = field(default_factory=dict)

    @property
    def rests(self) -> list[str]:
        return list(dict.fromkeys(filter(None, self.out.values())))

    def reasons(self) -> list[str]:
        return [*self.dropped.values(), *(f"Осталось: {rest}" for rest in self.rests)]

    def prefers_author(self, *, prefer_author: bool = False, urgent: bool = False) -> bool:
        routes = self.drop_routes.values()
        return (prefer_author or "author" in routes) and not (urgent or "urgent" in routes)


async def _taken(s: AsyncSession, room: str, *only: Any) -> dict[str, Taken]:
    """Первый PR записан при взятии, следующие сдал прежний держатель. Шаги каждого PR считаются от его сдачи."""
    rows = (await s.execute(select(Task, Event).join(Event, and_(
        Event.room == Task.room, Event.task_id == Task.task_id, Event.fencing_token == Task.fencing_token, or_(
            and_(Event.agent == NAME, Event.kind.in_(("claimed", "metadata_updated"))),
            and_(Event.kind == "metadata_updated", Event.data["action"].as_string() == HAND_IN)))).where(
        Task.room == room, Task.lease_holder == NAME, Task.status.in_(HELD_STATUSES), *only).order_by(Event.id))).all()
    found: dict[str, Taken] = {}
    for row, event in rows:
        data, card = event.data or {}, found.setdefault(row.task_id, Taken(row))
        if event.kind == "claimed" and data.get("via") == ACTION:
            card.pulls[data["repo"], data["pr"]] = []
        elif data.get("action") == HAND_IN and (pull := submitted_pull(row, data)) and pull not in card.out:
            card.pulls.setdefault(pull, [])
            card.dropped.pop(pull, None)
            card.drop_routes.pop(pull, None)
        elif data.get("action") == ACTION and (pull := (data["repo"], data["pr"])) in card.pulls:
            card.pulls[pull].append(Step(data["step"], event.at, data))
            if data["step"] in (DEPLOYED, DROPPED):
                del card.pulls[pull]
            if data["step"] == DROPPED:
                card.dropped[pull] = event.text or ""
                if route := data.get("return_route"):
                    card.drop_routes[pull] = route
            elif data["step"] == DEPLOYED:
                card.out[pull] = data.get("rest")
    return found


async def _handed(s: AsyncSession, room: str, *only: Any) -> list[tuple[Task, Pull, Event]]:
    """Сданные карточки и их PR, решает последняя сдача. Сдача: вызов room_task_qa_submit или state=review,
    тогда PR это последняя ссылка в refs."""
    end = aliased(Event)
    ended = select(func.max(end.id)).where(
        end.room == Task.room, end.task_id == Task.task_id, end.kind.in_(HAND_IN_ENDS)).correlate(Task).scalar_subquery()
    submitted = and_(Event.kind == "metadata_updated", Event.data["action"].as_string() == HAND_IN)
    rows = (await s.execute(select(Task, Event).join(
        Event, and_(Event.room == Task.room, Event.task_id == Task.task_id)).where(
        Task.room == room, or_(Event.kind == "review", submitted), Event.id > func.coalesce(ended, 0),
        or_(and_(Task.status.in_(HELD_STATUSES), Task.lease_holder.is_not(None), Task.lease_holder != NAME),
            and_(Task.status == OPEN, Task.lease_holder.is_(None))),  # аренда кончилась, сдача осталась
        *only).order_by(Event.id))).all()
    deployed = await deployed_pulls(s, room, {row.task_id for row, _ in rows})
    found: dict[str, tuple[Task, Pull, Event]] = {}
    before: dict[str, list[Pull]] = {}
    for row, event in rows:
        if event.kind == "review":
            # ссылка, которая уже была при вызове room_task_qa_submit, названный в нём PR не заменяет
            pull = next((p for p in pulls_of(row.refs)[-1:] if p not in before.get(row.task_id, ())), None)
        elif pull := submitted_pull(row, event.data):
            before[row.task_id] = pulls_of(event.data.get("refs"))
        if pull and (row.task_id, *pull) not in deployed and not is_personal(row):
            found[row.task_id] = row, pull, event
    return list(found.values())


async def releases() -> list[Release]:
    """Сданные PR включённых репозиториев, срочные первыми. Неподходящие PR возвращаем с причиной."""
    async with get_session() as s:
        found = [(card.row, pull, tuple(steps)) for card in (await _taken(s, ACCESS_ROOM)).values()
                 for pull, steps in card.pulls.items()]
        found += [(row, pull, ()) for row, pull, _ in await _handed(s, ACCESS_ROOM)]
        groups: dict[Pull, list[Card]] = {}
        for row, pull, steps in found:
            groups.setdefault(pull, []).append(Card(
                row.task_id, row.fencing_token, row.priority if row.priority is not None else 2,
                row.lease_holder == NAME, *pull, steps))
    ready = []
    for (repo, pr), cards in groups.items():
        if rule := rule_for(repo, pr):
            ready.append(Release(rule, pr, tuple(cards)))
        else:
            for card in cards:
                if card.ours:
                    await give_back(card, f"PR #{pr} ({repo}): нет действующего правила автовыпуска.")
    return sorted(ready, key=lambda release: min(card.priority for card in release.cards))


@asynccontextmanager
async def held(card: Card, *, deployed: bool = False) -> AsyncIterator[tuple[AsyncSession, Task]]:
    """Та же аренда карточки под блокировкой. Пауза, вопрос и передача останавливают выпуск: TaskBusy.
    deployed: правка уже на проде, открытый вопрос аренду больше не держит."""
    async with get_session() as s:
        row = await _locked(s, ACCESS_ROOM, card.task_id)
        if row is None or row.fencing_token != card.fence or (row.lease_holder == NAME) is not card.ours:
            raise TaskBusy(f"карточка {card.task_id} изменилась")
        if not (deployed and await qa.held_by_question_only(s, row)):
            await qa._guard(s, row)
        if await attestation_for(s, row.room, row.task_id):
            raise TaskBusy(f"карточку {card.task_id} закрывает подтверждение владельца")
        yield s, row


def _report(row: Task, text: str, now: datetime) -> None:
    row.last_progress_at, row.last_progress_text = now, text
    row.next_checkpoint_at, row.updated_at = now + CHECKPOINT, now


async def lease(s: AsyncSession, row: Task, pull: Pull, text: str, *, submitted_by: str | None = None) -> None:
    """Аренда переходит серверу: ноутбук прежнего держателя больше не нужен. Строку заблокировал вызывающий."""
    now, before = utc_naive_now(), (row.lease_holder, row.holder_instance)
    clear_holder_wait(row)
    move(row, IN_PROGRESS, by=By.HOLDER)
    give_lease(row, NAME, until=now + LEASE, session=None, account=None, instance=None, epoch=None)
    _report(row, text, now)
    await record_event(s, room=row.room, task_id=row.task_id, kind="claimed", agent=NAME, source_kind=SERVICE,
                       fencing_token=row.fencing_token, text=text,
                       data={"via": ACTION, "repo": pull[0], "pr": pull[1], "from": before[0],
                             "from_instance": before[1], "return_to": before[0] or submitted_by})


async def _submission(s: AsyncSession, row: Task, card: Card) -> Event:
    """Действующая сдача этого PR. Под блокировкой: сдачу могли отменить после чтения списка."""
    for _, pull, event in await _handed(s, row.room, Task.task_id == row.task_id):
        if pull == (card.repo, card.pr):
            return event
    raise TaskBusy("сдачу отменили")


async def refuse(card: Card, reason: str) -> None:
    """Сданный PR, который выпуск не берёт: карточка сразу возвращается исполнителю, без сообщения о взятии.
    Взятие и возврат идут одной транзакцией, поэтому сдача гасится и повторный такт ничего не пишет."""
    try:
        async with held(card) as (s, row):
            submission = await _submission(s, row, card)
            text = f"{RETURN} PR #{card.pr}: {reason}"
            await lease(s, row, (card.repo, card.pr), text, submitted_by=submission.agent)
            await _return(s, row, text, prefer_author=True)
    except TaskBusy as exc:
        log.info("return of %s waits: %s", card.task_id, exc)


async def take(card: Card) -> bool:
    try:
        async with held(card) as (s, row):
            submission = await _submission(s, row, card)
            holder = row.lease_holder
            text = f"Выпуск PR #{card.pr} ведёт сервер"
            await lease(s, row, (card.repo, card.pr), text, submitted_by=submission.agent)
            if holder:
                await add_message(s, room=row.room, task_id=row.task_id,
                                  message_id=f"auto-release-{row.task_id[:80]}-{row.fencing_token}",
                                  from_agent=NAME, to_agent=holder, status="info",
                                  body=f"{text}: слияние, выкладка и закрытие карточки. Сам не сливай. "
                                       "Следующий PR этой карточки сдай через room_task_qa_submit с прежним "
                                       "fencing_token. "
                                       "Не получится, карточка вернётся в очередь с причиной.")
            return True
    except TaskBusy as exc:
        log.info("release of %s waits: %s", card.task_id, exc)
        return False


async def _journal(s: AsyncSession, row: Task, card: Card, step: str, text: str, now: datetime, data: dict) -> Event:
    return await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", agent=NAME, at=now,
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


def _names(pulls: Iterable[Pull]) -> str:
    return ", ".join(f"PR #{number}" for _, number in pulls)


async def finish(card: Card, *, merge: str, said: str, pull_body: str | None, deploy: int | None = None) -> bool:
    """Правка вышла: записать её и закрыть карточку, если это последний её PR. False: закрыть пока нельзя, повторит следующий такт.
    Открытый вопрос остаётся открытым: сервер отпускает карточку в blocked, в очередь её вернёт ответ."""
    try:
        async with held(card, deployed=True) as (s, row):
            text = f"Слито {merge}, {said}"
            await _journal(s, row, card, DEPLOYED, text, utc_naive_now(), {"merge": merge, "deploy": deploy, "rest": rest_of(pull_body)})
            card_now = (await _taken(s, row.room, Task.task_id == row.task_id))[row.task_id]
            if card_now.pulls:
                _report(row, f"{text}. Жду {_names(card_now.pulls)}", utc_naive_now())
                return True
            asked = (await owner_awaited(s, row)).question
            if card_now.dropped:
                await _return(s, row, "\n".join((*card_now.reasons(), text)),
                              prefer_author=card_now.prefers_author(), asked=asked)
                return True
            result, rest = await owner_text(s, row, pull_body, card_now.rests)
            if rest:
                await release_held(s, row, status="blocked", note=f"{text}. Карточка не закрыта, осталось: {rest}")
            elif await continue_after(s, row, card_now.out):
                await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated",
                                   agent=NAME, source_kind=SERVICE, fencing_token=row.fencing_token,
                                   data={"action": NEXT_STEP})
                await release_held(s, row, status="blocked" if asked else "open",
                                   note=f"{text}. {f'{ASKED}. ' if asked else ''}Продолжить с первого неотмеченного шага.")
            elif asked:
                await release_held(s, row, status="blocked", note=f"{text}. {ASKED}.")
            else:
                await release_held(s, row, status="done", note=text, owner_result=result)
            return True
    except TaskBusy as exc:
        log.warning("release of %s is out, the card stays: %s", card.task_id, exc)
        return False


async def give_back(card: Card, reason: str, *, urgent: bool = False, prefer_author: bool = False) -> bool:
    """Карточка снова в очереди с причиной. Тот же PR можно сдать ещё раз. urgent: первой и любому исполнителю.
    Другой её PR ещё в работе: причину узнаёт прежний держатель, а карточка вернётся после этого PR."""
    try:
        async with held(card) as (s, row):
            card_now = (await _taken(s, row.room, Task.task_id == row.task_id))[row.task_id]
            if (card.repo, card.pr) not in card_now.pulls:
                return False
            if urgent:
                row.priority, row.auto_pickup = 0, True
            text = f"{RETURN} {reason}"
            if others := [pull for pull in card_now.pulls if pull != (card.repo, card.pr)]:
                now = utc_naive_now()
                route = "urgent" if urgent else "author" if prefer_author else None
                event = await _journal(s, row, card, DROPPED, text, now, {"return_route": route} if route else {})
                _report(row, text, now)
                await _tell(s, row, f"{text}\nКарточку пока держит сервер: ждёт {_names(others)}. Исправленный PR "
                                    "сдай через room_task_qa_submit с прежним fencing_token.", f"drop-{event.id}")
                return True
            await _return(s, row, "\n".join((text, *card_now.reasons())),
                          prefer_author=card_now.prefers_author(prefer_author=prefer_author, urgent=urgent))
            return True
    except TaskBusy as exc:
        log.warning("card %s is not returned: %s", card.task_id, exc)
        return False


async def _tell(s: AsyncSession, row: Task, text: str, mark: str) -> str | None:
    """Сообщение тому, кто карточку вёл. Серверный исполнитель берёт её из очереди сам."""
    taken = await taken_by_server(s, row)
    data = (taken.data or {}) if taken else {}
    before = data.get("return_to") or data.get("from")
    if before and not before.startswith(BROKER_PREFIX):
        await add_message(s, room=row.room, task_id=row.task_id, message_id=f"auto-release-back-{row.task_id[:80]}-{mark}",
                          from_agent=NAME, to_agent=before, status="request", body=text)
        return before
    return None


async def _return(s: AsyncSession, row: Task, text: str, *, prefer_author: bool, asked: bool = False) -> None:
    author = await _tell(s, row, text, str(row.fencing_token))
    await release_held(s, row, status="blocked" if asked else "open", note=f"{text}\n{ASKED}." if asked else text,
                       keep_wait=False)
    if author and prefer_author:
        await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", agent=NAME,
                           source_kind=SERVICE, fencing_token=row.fencing_token,
                           data={"action": RETURN_AUTHOR, "author": author})
