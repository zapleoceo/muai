"""Карточки исполнителя, которого система забывает: снять с него и вернуть в общую очередь.

Вопрос, ожидание, пауза владельца, проверка результата и блокировка остаются как были: карточка только
перестаёт числиться за ушедшим. Личные карточки, живую аренду и карточку, предложенную другому, возврат
не трогает. Что он успел, следующий видит в карточке и в её журнале."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.name_book import registered_name
from vera_shared.room.answer_requeue import requeue_answered
from vera_shared.room.lease_instances import SESSION_KEY
from vera_shared.room.owner_block import owner_wait, unresolved_questions
from vera_shared.room.personal import is_personal
from vera_shared.room.review_guard import under_review
from vera_shared.room.source_kind import HUMAN, SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import ASSIGNED
from vera_shared.room.task_lease import _unconfirmed_voice, clear_holder_wait
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.transitions import (
    CHECKPOINT,
    DEVICE,
    LEASE,
    SESSION,
    By,
    drop_lease,
    return_to_queue,
)
from vera_shared.voice_help.attest_state import attestation_for

FINAL = FINAL_STATUSES
FORGOTTEN = "executor_forgotten"
HISTORY = 50
PROGRESS_CHARS = 1000
DONE, LAST = "Уже сделано. ", "последний прогресс: "
_PULL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+|\bPR\s*#\d+")
_BRANCH = re.compile(r"\b(?:claude|codex|dot|feat|feature|fix|refactor)/[\w.-]+(?:/[\w.-]+)*\w")


def held_by(instance_id: Any, principal: Any, session: Any) -> Any:
    """Карточка за экземпляром. Старый клиент без instance узнаётся по учётке и метке сессии, без метки никак."""
    if session is None:
        return Task.holder_instance == instance_id
    return or_(Task.holder_instance == instance_id, and_(
        Task.holder_instance.is_(None), Task.lease_holder == principal, func.lower(Task.holder_session) == session))


async def done_so_far(s: AsyncSession, row: Task) -> str:
    """Последний прогресс, PR и ветка из ссылок и журнала карточки. Записей нет: пустая строка."""
    event = Event
    texts = [str(ref.get("ref") or ref.get("url") or "") for ref in row.refs or () if isinstance(ref, dict)]
    for text, data in await s.execute(select(event.text, event.data).where(
            event.room == row.room, event.task_id == row.task_id,
            event.kind.in_(("progress", "released", "blocked", "review", "qa_submitted")))
            .order_by(event.id.desc()).limit(HISTORY)):
        texts += [text or "", " ".join(str(v) for v in (data or {}).values() if isinstance(v, str))]
    found = [next((m[0] for text in texts if (m := pattern.search(text))), None) for pattern in (_PULL, _BRANCH)]
    parts = [f"{name}: {value}" for name, value in zip(("PR", "ветка"), found, strict=True) if value]
    last = row.last_progress_text or ""
    if last.startswith(DONE):  # карточку возвращают не первый раз
        last = last.partition(LAST)[2]
    if last:
        parts.append(LAST + last[:PROGRESS_CHARS])
    return DONE + "; ".join(parts) if parts else ""


async def _kept_off_pool(s: AsyncSession, row: Task) -> bool:
    """Автоподбор выключил человек, или карточка живёт в Jira."""
    if any(isinstance(ref, dict) and ref.get("kind") == "jira" for ref in row.refs or ()):
        return True
    changes = await s.scalars(select(Event.data).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.source_kind == HUMAN,
        Event.data.is_not(None)).order_by(Event.id.desc()))
    for data in changes:
        value = (data.get("after") or {}).get("auto_pickup", data.get("auto_pickup")) if isinstance(data, dict) else None
        if value in (True, False, "on", "off"):
            return value in (False, "off")
    return False


async def _return(s: AsyncSession, row: Task, gone: Instance, session: str | None, now: datetime) -> None:
    was, holder = row.status, row.lease_holder
    if row.holder_instance == gone.instance_id or not row.holder_instance and holder:
        drop_lease(row, (*LEASE, *SESSION, *DEVICE, *CHECKPOINT))
    if session and (row.responsible or "").casefold() == session.casefold():
        row.responsible = None
        if row.waiting_reason == ASSIGNED:
            clear_holder_wait(row)
    row.auto_pickup = row.auto_pickup or not await _kept_off_pool(s, row)
    row.updated_at = now
    summary = await done_so_far(s, row)
    row.last_progress_text = summary or row.last_progress_text
    if row.status == "in_progress" and not row.lease_holder:
        questions = await unresolved_questions(s, row.room, row.task_id)
        if questions:
            await requeue_answered(s, row)
        elif not (owner_wait(row) or row.recovery_hold or _unconfirmed_voice(row.refs)
                  or await under_review(s, row) or await attestation_for(s, row.room, row.task_id)):
            return_to_queue(row, by=By.FORGOTTEN, reset=(), now=now)
    who = await registered_name(s, gone.principal, session, gone.label)
    await record_event(
        s, room=row.room, task_id=row.task_id, kind="watchdog_action", agent="watchdog", source_kind=SERVICE,
        text=f"Исполнитель {who} давно не на связи, "
             f"{'карточка снова в общей очереди' if row.status == 'open' else 'карточка за ним больше не числится'}. "
             f"{summary}".rstrip(), fencing_token=row.fencing_token,
        data={"action": FORGOTTEN, "previous_holder": holder, "session": session, "from": was, "to": row.status,
              "auto_pickup": row.auto_pickup})


def _may_return(now: datetime) -> Any:
    return and_(Task.status.not_in(FINAL), Task.personal.is_not(True), Task.pending_handoff_to.is_(None),
                or_(Task.lease_until.is_(None), Task.lease_until <= now))


async def count_cards(s: AsyncSession, gone: list[str], now: datetime) -> int:
    """Сколько карточек вернул бы уход всех этих экземпляров. Только чтение."""
    name = func.lower(Instance.client_info[SESSION_KEY].as_string())
    named = name == func.lower(Task.responsible)
    mine = or_(exists().where(Instance.instance_id.in_(gone), held_by(Instance.instance_id, Instance.principal, name)),
               and_(exists().where(Instance.instance_id.in_(gone), named),
                    ~exists().where(Instance.instance_id.not_in(gone), named)))
    return sum(not is_personal(row) for row in await s.scalars(select(Task).where(_may_return(now), mine)))


async def return_cards(s: AsyncSession, gone: Instance, now: datetime) -> int | None:
    """Число возвращённых карточек. None: карточка занята другой операцией, забывать ещё рано."""
    session = (gone.client_info or {}).get(SESSION_KEY)
    name = session.casefold() if isinstance(session, str) else None
    mine = held_by(gone.instance_id, gone.principal, name)
    if name and not await s.scalar(select(exists().where(
            Instance.instance_id != gone.instance_id,
            func.lower(Instance.client_info[SESSION_KEY].as_string()) == name))):
        mine = or_(mine, func.lower(Task.responsible) == name)
    query = select(Task).where(_may_return(now), mine).order_by(Task.room, Task.task_id)
    expected = await s.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    rows = list(await s.scalars(query.with_for_update(skip_locked=True).execution_options(populate_existing=True)))
    if len(rows) != expected:
        return None
    rows = [row for row in rows if not is_personal(row)]  # старая строка без отметки: решает проект
    for row in rows:
        await _return(s, row, gone, name and session, now)
    return len(rows)
