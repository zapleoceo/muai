"""Очередь выпуска для PR серверного разработчика и возврат замечаний, присланных сообщением.

`enter` ставит свободную сданную карточку в очередь: получатель выпуска и срок видны в причине ожидания
(vera_shared.room.release_queue), а просроченная карточка попадает в «застряли». `RemarkWatch.poke` раз в минуту
читает сообщения комнаты к карточкам очереди. Замечание проверяющего, присланное сообщением, возвращает карточку
тому, кто сдал работу, с текстом замечания. Новых прав ни то, ни другое не даёт: отправитель обязан уже иметь
допуск к проекту, а брать и сливать работу по-прежнему может только получатель выпуска."""
from __future__ import annotations

import logging

from sqlalchemy import func, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch.retry_repo import REVIEW_REMARK
from vera_shared.office.executors.broker_alerts import post_alert
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.executors.broker_release import MAX_NOTE
from vera_shared.office.executors.broker_return_kinds import REWORK_LIMIT, REWORK_NOTE, other_agent
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.routing import policy_repo
from vera_shared.redact_view import redact_view
from vera_shared.room import messages, release_queue
from vera_shared.room.owner_block import owner_block
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import clear_holder_wait
from vera_shared.room.task_store import _locked
from vera_shared.room.transitions import By, return_to_queue
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

QUEUED = "release_queued"
WHY = "замечания проверяющего пришли сообщением"
#: замечаний из сообщений в одном возврате и длина каждого
MAX_REMARKS, MAX_REMARK = 5, 1500
#: статусы сообщения, которыми просят действие; прочее (info, ack) замечанием не считается
ASKING = ("request", "blocked")
#: столько сообщений карточки читается за проход
READ_LIMIT = 50


async def enter(*, room: str, task_id: str, owner: str | None, pr_url: str, why: str | None = None) -> bool:
    """Свободная сданная карточка без другого ожидания встаёт в очередь выпуска. False — не встала."""
    now = utc_naive_now()
    try:
        async with get_session() as s:
            row = await _locked(s, room, task_id)
            if (row is None or row.status != "blocked" or row.lease_holder is not None
                    or row.waiting_until is not None or (await owner_block(s, row)).active):
                return False  # пауза, ожидание или вопрос владельца: очередь их не снимает
            seen = await s.scalar(select(func.max(RoomMessageRow.id)).where(
                RoomMessageRow.room == room, RoomMessageRow.task_id == task_id)) or 0
            row.waiting_until = release_queue.due_at(owner, now)
            row.waiting_reason = release_queue.reason(owner, pr_url, why)
            row.updated_at = now
            await record_event(s, room=room, task_id=task_id, kind="metadata_updated", source_kind=SERVICE,
                               text=row.waiting_reason,
                               data={"action": QUEUED, "owner": owner, "pr": pr_url, "seen": seen,
                                     "due": row.waiting_until.isoformat()})
            await s.commit()
            return True
    except Exception as exc:  # очередь не должна терять уже сданный прогон
        log.warning("release queue of %s not written: %s", task_id, type(exc).__name__)
        return False


async def _developer(s, room: str, task_id: str) -> str | None:
    """Серверный исполнитель, который последним освободил карточку со сдачей."""
    ev = RoomTaskEventRow
    return await s.scalar(select(ev.agent).where(
        ev.room == room, ev.task_id == task_id, ev.kind == "released",
        ev.agent.startswith(BROKER_PREFIX, autoescape=True)).order_by(ev.id.desc()).limit(1))


async def _seen(s, room: str, task_id: str) -> int:
    ev = RoomTaskEventRow
    data = await s.scalar(select(ev.data).where(
        ev.room == room, ev.task_id == task_id, ev.kind == "metadata_updated",
        ev.data["action"].as_string() == QUEUED).order_by(ev.id.desc()).limit(1))
    return int((data or {}).get("seen") or 0)


def _is_remark(message: dict, developer: str) -> bool:
    """Просьба разработчику или явный «Возврат на доработку:» от агента, а не служебная запись."""
    if not other_agent(message["from"]):
        return False
    body = message["body"] or ""
    return bool(REWORK_NOTE.match(body) or (message["status"] in ASKING and message["to"] == developer))


async def _remarks(s, row: RoomTaskRow, developer: str) -> list[dict]:
    found = [m for m in await messages.history(room=row.room, limit=READ_LIMIT, task_id=row.task_id,
                                                after_id=await _seen(s, row.room, row.task_id))
             if _is_remark(m, developer)]
    grant = await policy_repo.current_grant(s, ACCESS_ROOM, row.project)
    allowed = policy_repo.principals_of(grant)
    return [m for m in found if m["from"] in allowed][-MAX_REMARKS:]


async def _return(row_key: tuple[str, str]) -> None:
    room, task_id = row_key
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if row is None or not release_queue.queued(row):
            return
        if (await owner_block(s, row)).active:
            return  # блок владельца снимает только владелец: ничего не меняем
        past = await pickup_returns(s, room, task_id)
        developer = await _developer(s, room, task_id)
        if not (past.submitted and past.by_broker) or developer is None:
            return  # работу сдал не серверный разработчик: её вернёт тот, кто её сдал
        found = await _remarks(s, row, developer)
        if not found:
            return
        if past.reworks >= REWORK_LIMIT:
            asked = f"{room}:{task_id}:{past.reworks + 1}"
            await post_alert(
                f"broker-reworks:{asked}", developer,
                f"Карточка {task_id}: замечания к PR пришли сообщением, но доработок уже {past.reworks}, "
                "больше серверные исполнители сами не берут. Решите, кто её доведёт.", room=room, task_id=task_id)
            return
        text = "\n".join(f"{m['from']}: {redact_view(m['body'].strip())[:MAX_REMARK]}" for m in found)
        line = f"Замечания от {', '.join(dict.fromkeys(m['from'] for m in found))} пришли сообщением"
        now = utc_naive_now()
        clear_holder_wait(row)
        return_to_queue(row, by=By.REMARK, now=now)
        row.note = f"{line}. Карточка вернулась разработчику. {row.note or ''}"[:MAX_NOTE]
        await record_event(s, room=room, task_id=task_id, kind="unblocked", agent=developer,
                           source_kind=SERVICE, text=line,
                           data={"action": REVIEW_REMARK, "remarks": text, "why": WHY, "from_base": False,
                                 "messages": [m["id"] for m in found]})
        await s.commit()


class RemarkWatch:
    """Один проход по карточкам очереди выпуска. Сбой одной не мешает остальным."""

    async def poke(self) -> None:
        async with get_session() as s:
            keys = [(row.room, row.task_id) for row in await s.scalars(select(RoomTaskRow).where(
                RoomTaskRow.room == ACCESS_ROOM, RoomTaskRow.status == "blocked",
                RoomTaskRow.lease_holder.is_(None), RoomTaskRow.waiting_until.is_not(None),
                RoomTaskRow.waiting_reason.startswith(release_queue.QUEUE_MARK, autoescape=True)))]
        for key in keys:
            try:
                await _return(key)
            except Exception as exc:
                log.warning("remarks of card %s: %s", key[1], type(exc).__name__)
