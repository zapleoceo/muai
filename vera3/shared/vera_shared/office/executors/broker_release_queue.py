"""Очередь выпуска для PR серверного разработчика и возврат замечаний, присланных сообщением.

`enter` ставит свободную сданную карточку в очередь: получатель выпуска и срок видны в причине ожидания
(vera_shared.room.release_queue), а просроченная карточка попадает в «застряли». `RemarkWatch.poke` раз в минуту
смотрит карточки очереди и сданные карточки без ожидания. Замечание сообщением или BLOCK на GitHub возвращает карточку
тому, кто сдал работу, с текстом замечания. Новых прав ни то, ни другое не даёт: отправитель обязан уже иметь
допуск к проекту, а брать и сливать работу по-прежнему может только получатель выпуска."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import httpx
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch.retry_repo import REVIEW_REMARK
from vera_shared.office.executors.broker_alerts import post_alert
from vera_shared.office.executors.broker_ci_github import block_remarks
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.executors.broker_release import MAX_NOTE
from vera_shared.office.executors.broker_return_kinds import (
    REWORK_LIMIT,
    REWORK_NOTE,
    Handed,
    other_agent,
)
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.revision_snapshot import read_snapshots
from vera_shared.office.routing import policy_repo
from vera_shared.redact_view import redact_view
from vera_shared.room import messages, release_queue
from vera_shared.room.owner_block import owner_block, snooze_until
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import clear_holder_wait
from vera_shared.room.task_store import _locked
from vera_shared.room.transitions import By, return_to_queue
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

QUEUED = "release_queued"
WHY = "замечания проверяющего пришли сообщением"
WHY_GITHUB = "проверяющий остановил PR на GitHub"
GITHUB = "отзыв на GitHub"
_PULL = re.compile(r"https://github\.com/zapleoceo/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")
#: замечаний из сообщений в одном возврате и длина каждого
MAX_REMARKS, MAX_REMARK = 5, 1500
#: статусы сообщения, которыми просят действие; прочее (info, ack) замечанием не считается
ASKING = ("request", "blocked")
#: столько сообщений карточки читается за проход
READ_LIMIT = 50


@dataclass(frozen=True)
class _ReviewBlock:
    version: Handed
    hand_in_id: int
    fence: int
    text: str


async def enter(*, room: str, task_id: str, owner: str | None, pr_url: str, why: str | None = None) -> bool:
    """Свободная сданная карточка без другого ожидания встаёт в очередь выпуска. False — не встала."""
    try:
        async with get_session() as s:
            row = await _locked(s, room, task_id)
            if row is None or not await queue(s, row, owner, pr_url, why):
                return False
            await s.commit()
            return True
    except Exception as exc:  # очередь не должна терять уже сданный прогон
        log.warning("release queue of %s not written: %s", task_id, type(exc).__name__)
        return False


async def queue(s: AsyncSession, row: RoomTaskRow, owner: str | None, pr_url: str, why: str | None = None) -> bool:
    """То же для строки под блокировкой вызывающего, он и фиксирует запись."""
    if (row.status != "blocked" or row.lease_holder is not None or row.waiting_until is not None
            or (await owner_block(s, row)).active):
        return False  # пауза, ожидание или вопрос владельца: очередь их не снимает
    now = utc_naive_now()
    row.waiting_until = release_queue.due_at(owner, now)
    row.waiting_reason = release_queue.reason(owner, pr_url, why)
    row.updated_at = now
    await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", source_kind=SERVICE,
                       text=row.waiting_reason, data={"action": QUEUED, "owner": owner, "pr": pr_url,
                                                      "due": row.waiting_until.isoformat()})
    return True


async def _hand_in(s, room: str, task_id: str) -> RoomTaskEventRow | None:
    """Последняя сдача серверного исполнителя. None, если после неё карточку отпустил кто-то другой."""
    ev = RoomTaskEventRow
    last = await s.scalar(select(ev).where(
        ev.room == room, ev.task_id == task_id, ev.kind == "released").order_by(ev.id.desc()).limit(1))
    return last if last is not None and (last.agent or "").startswith(BROKER_PREFIX) else None


async def _seen(s, hand_in: RoomTaskEventRow) -> int:
    """Последнее сообщение до этой сдачи. Проверяющий пишет и пока идёт CI, до очереди выпуска."""
    msg = RoomMessageRow
    return await s.scalar(select(func.max(msg.id)).where(
        msg.room == hand_in.room, msg.task_id == hand_in.task_id, msg.created_at <= hand_in.at)) or 0


def _is_remark(message: dict, developer: str) -> bool:
    """Просьба разработчику или явный «Возврат на доработку:» от агента, а не служебная запись."""
    if not other_agent(message["from"]):
        return False
    body = message["body"] or ""
    return bool(REWORK_NOTE.match(body) or (message["status"] in ASKING and message["to"] == developer))


async def _remarks(s, row: RoomTaskRow, hand_in: RoomTaskEventRow) -> list[dict]:
    found = [m for m in await messages.history(room=row.room, limit=READ_LIMIT, task_id=row.task_id,
                                                after_id=await _seen(s, hand_in))
             if _is_remark(m, hand_in.agent)]
    grant = await policy_repo.current_grant(s, ACCESS_ROOM, row.project)
    allowed = policy_repo.principals_of(grant)
    return [m for m in found if m["from"] in allowed][-MAX_REMARKS:]


def _waits(row: RoomTaskRow) -> bool:
    """Сданная карточка ждёт выпуска: в очереди или без всякого ожидания, когда её никто не ведёт."""
    return release_queue.queued(row) or bool(row.status == "blocked" and not row.lease_holder
                                             and not row.waiting_until and not row.waiting_reason)


async def _returnable(s: AsyncSession, row: RoomTaskRow) -> bool:
    if row.lease_holder is not None or row.pending_handoff_to or row.recovery_hold or not _waits(row):
        return False
    until = await snooze_until(s, row.room, row.task_id)
    return (until is None or until <= utc_naive_now()) and not (await owner_block(s, row)).active


async def _github_block(room: str, task_id: str, client: httpx.AsyncClient | None) -> _ReviewBlock | None:
    """Read the exact submission and its review before locking the card for the return."""
    if client is None:
        return None
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (room, task_id))
        if row is None or not await _returnable(s, row):
            return None
        past = await pickup_returns(s, room, task_id)
        hand_in = await _hand_in(s, room, task_id)
        handed: Handed | None = past.handed
        found = _PULL.fullmatch(handed.pr or "") if handed else None
        if not (past.submitted and past.by_broker) or hand_in is None or handed is None or not found or not handed.sha:
            return None
        hand_in_id, fence = hand_in.id, row.fencing_token
        pair = (found[1], int(found[2]))
        snap = (await read_snapshots(s, [pair])).get(pair)
        facts = (snap.facts or {}) if snap and snap.checked else {}
    # The snapshot is a hint to limit GitHub requests, never permission to return a card.
    if (facts.get("review") != "block" or facts.get("sha") != handed.sha
            or facts.get("state") not in ("open", "draft")):
        return None
    try:
        text = await block_remarks(client, *pair, handed.sha)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        log.warning("review of card %s not read: %s", task_id, type(exc).__name__)
        return None
    return _ReviewBlock(handed, hand_in_id, fence, text) if text else None


async def remarks_since(s, row: RoomTaskRow) -> list[str]:
    """Что проверяющие написали после последней сдачи серверного исполнителя."""
    hand_in = await _hand_in(s, row.room, row.task_id)
    return [_said(m) for m in await _remarks(s, row, hand_in)] if hand_in else []


def _said(message: dict) -> str:
    return f"{message['from']}: {redact_view(message['body'].strip())[:MAX_REMARK]}"


async def _return(row_key: tuple[str, str], client: httpx.AsyncClient | None = None) -> None:
    room, task_id = row_key
    over = await _return_locked(room, task_id, client)
    if over is None:
        return
    # Сообщение берёт ту же строку карточки: писать его можно только после её освобождения.
    developer, reworks = over
    await post_alert(
        f"broker-reworks:{room}:{task_id}:{reworks + 1}", developer,
        f"Карточка {task_id}: к PR есть замечания, но доработок уже {reworks}, "
        "больше серверные исполнители сами не берут. Решите, кто её доведёт.", room=room, task_id=task_id)


async def _return_locked(room: str, task_id: str, client: httpx.AsyncClient | None) -> tuple[str, int] | None:
    """Вернуть карточку разработчику. Ответ: кто сдал и сколько было доработок, если предел исчерпан."""
    block = await _github_block(room, task_id, client)
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if row is None or not await _returnable(s, row):
            return None
        past = await pickup_returns(s, room, task_id)
        hand_in = await _hand_in(s, room, task_id)
        if not (past.submitted and past.by_broker) or hand_in is None:
            return None  # работу сдал или отложил не серверный разработчик: её вернёт тот, кто это сделал
        developer = hand_in.agent
        found = await _remarks(s, row, hand_in)
        stopped = (block is not None and past.handed == block.version
                   and hand_in.id == block.hand_in_id and row.fencing_token == block.fence)
        if not found and not stopped:
            return None
        if past.reworks >= REWORK_LIMIT:
            return developer, past.reworks
        parts = [_said(m) for m in found]
        if block is not None and stopped:
            parts.append(f"{GITHUB}: {block.text[:MAX_REMARK]}")
        line = (f"Замечания от {', '.join(dict.fromkeys(m['from'] for m in found))} пришли сообщением" if found
                else "Проверяющий остановил PR на GitHub")
        await _hand_back(s, row, developer, parts, line, WHY if found else WHY_GITHUB, [m["id"] for m in found])
        return None


async def _hand_back(s: AsyncSession, row: RoomTaskRow, developer: str, parts: list[str], line: str, why: str,
                     message_ids: list[int]) -> None:
    clear_holder_wait(row)
    return_to_queue(row, by=By.REMARK, now=utc_naive_now())
    row.note = f"{line}. Карточка вернулась разработчику. {row.note or ''}"[:MAX_NOTE]
    await record_event(s, room=row.room, task_id=row.task_id, kind="unblocked", agent=developer,
                       source_kind=SERVICE, text=line,
                       data={"action": REVIEW_REMARK, "remarks": parts[0], "more": parts[1:], "why": why,
                             "from_base": False, "messages": message_ids})
    await s.commit()


async def needs_rework(s: AsyncSession, row: RoomTaskRow) -> bool:
    """Есть замечания, с которыми разработчик ещё может вернуться: о выпуске не просят."""
    return bool(await remarks_since(s, row)
                and (await pickup_returns(s, row.room, row.task_id)).reworks < REWORK_LIMIT)


async def return_remarked(s: AsyncSession, row: RoomTaskRow) -> bool:
    """Замечания, пришедшие за время CI, возвращают карточку вместо запроса на выпуск. Пауза её оставляет."""
    until = await snooze_until(s, row.room, row.task_id)
    if (until and until > utc_naive_now()) or (await owner_block(s, row)).active or not await needs_rework(s, row):
        return False
    hand_in = await _hand_in(s, row.room, row.task_id)
    found = await _remarks(s, row, hand_in) if hand_in else []
    if not hand_in or not found:
        return False
    await _hand_back(s, row, hand_in.agent, [_said(m) for m in found],
                     f"Замечания от {', '.join(dict.fromkeys(m['from'] for m in found))} пришли за время CI",
                     WHY, [m["id"] for m in found])
    return True


class RemarkWatch:
    """Один проход по сданным карточкам, которые ждут выпуска. Сбой одной не мешает остальным."""

    async def poke(self, client: httpx.AsyncClient | None = None) -> None:
        """Без клиента GitHub читаются только сообщения."""
        task = RoomTaskRow
        queued = and_(task.waiting_until.is_not(None),
                      task.waiting_reason.startswith(release_queue.QUEUE_MARK, autoescape=True))
        async with get_session() as s:
            keys = [(row.room, row.task_id) for row in await s.scalars(select(task).where(
                task.room == ACCESS_ROOM, task.status == "blocked", task.lease_holder.is_(None),
                or_(queued, and_(task.waiting_until.is_(None), task.waiting_reason.is_(None)))))]
        for key in keys:
            try:
                await _return(key, client)
            except Exception as exc:
                log.warning("remarks of card %s: %s", key[1], type(exc).__name__)
