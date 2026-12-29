"""Сторож задач комнаты: один проход `run_once` и запись состояния в `watchdog_state`.

Не зависит от исполнителей: читает только таблицы комнаты. Каждая задача
обрабатывается в своей транзакции под блокировкой строки; решения — в
`watchdog_rules.decide`. Сторож ничего не удаляет и не трогает паузу, вопрос
владельцу, готовые и отменённые задачи (attention их не пропускает в правила).
Ответ владельца на карточку без живой аренды возвращает её в очередь в любом проекте.
В проектах OFFICE_SELF_PICKUP вышедший срок освобождает карточку молча, а живая аренда
без прогресса получает один запрос держателю без эскалации. Запросы одного прохода к одной сессии идут одним сообщением. Из пачки спрашивается одна карточка:
та, которую сессия ведёт сейчас (`batch_claims.turn`).
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow, WatchdogStateRow
from vera_shared.office import batch_claims, delivered
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.answer_requeue import left_with_answer, requeue_answered
from vera_shared.room.attention import (
    ANSWERED,
    IN_PROGRESS,
    LEASE_EXPIRED,
    STALE_PROGRESS,
    Attention,
    humanize,
)
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import is_personal
from vera_shared.room.review_guard import under_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import _unconfirmed_voice, clear_holder_wait
from vera_shared.room.transitions import By, left_by, return_to_queue
from vera_shared.room.watchdog_rules import Action, decide
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)
STATE_NAME = "room"
AGENT = "watchdog"
VOICE_DISPATCHER = "vera"  # свои просроченные карточки он продлевает и доводит сам
CANDIDATE_STATUSES = ("in_progress",)


async def _candidates(s: AsyncSession, now: datetime) -> list[tuple[str, str]]:
    rows = (await s.execute(select(RoomTaskRow.room, RoomTaskRow.task_id).where(
        or_(and_(RoomTaskRow.status.in_(CANDIDATE_STATUSES), RoomTaskRow.lease_holder.is_not(None)),
            left_with_answer(now))))).all()
    return [(row[0], row[1]) for row in rows]


async def _context(s: AsyncSession, row: RoomTaskRow,
                   ) -> tuple[datetime | None, str | None, bool, dict[str, datetime | None]]:
    ev = RoomTaskEventRow
    base = (ev.room == row.room, ev.task_id == row.task_id, ev.fencing_token == row.fencing_token)
    taken = (await s.execute(select(ev.at, ev.data, ev.id).where(
        *base, ev.kind.in_(("claimed", "handoff_accept", "rebind"))).order_by(ev.id.desc()).limit(1)
    )).first()
    # a holder that wrote late goes on under the same number, so only an expiry after that counts
    expired = (await s.execute(select(ev.id).where(*base, ev.kind == "lease_expired", ev.id > (taken.id if taken else 0))
                               .limit(1))).scalar_one_or_none()
    acts = await s.execute(select(ev.at, ev.data).where(*base, ev.kind == "watchdog_action")
                           .order_by(ev.id))
    notices: dict[str, datetime | None] = {}
    for at, data in acts:
        if data and (mark := data.get("checkpoint")):
            if data.get("action") == "escalate":
                notices[mark] = None
            else:
                notices[mark] = datetime.fromisoformat(data["sent_at"]) if "sent_at" in data else at
    claimed, data = taken[:2] if taken else (None, None)
    return claimed, (data or {}).get(batch_claims.BATCH), expired is not None, notices


async def _apply(s: AsyncSession, row: RoomTaskRow, a: Action, now: datetime) -> None:
    verify = await delivered.only_rest(s, row, now=now, check_before_pickup=True) if a.reopen else {}
    data = {**(a.data or {}), **left_by(row)} if a.kind == "lease_expired" else a.data
    await record_event(s, room=row.room, task_id=row.task_id, kind=a.kind,
                       fencing_token=row.fencing_token, text=a.text,
                       data={**(data or {}), **verify} if verify else data,
                       source_kind=SERVICE)
    if a.reopen:
        return_to_queue(row, by=By.WATCHDOG, now=now)
    if (a.notify or a.broadcast) and not await attestation_for(s, row.room, row.task_id):
        text = a.text
        if a.reopen:
            text += ". Свободный исполнитель, сверьте карточку и возьмите её через claim."
        elif a.kind == "lease_expired":
            text += ". PM, сверьте держателя и помогите восстановить работу по карточке."
        await add_message(
            s, room=row.room, message_id=f"watchdog-{uuid.uuid4().hex[:16]}",
            from_agent=AGENT, to_agent=a.notify, task_id=row.task_id,
            body=f"Сторож: {text} ({row.task_id})", status="request")


@dataclass(frozen=True)
class Reminder:
    """Запрос держателю, который ждёт отправки: карточка, какой её увидел проход, и текст."""
    row: RoomTaskRow
    action: Action


def _same_silence(old: RoomTaskRow, new: RoomTaskRow) -> bool:
    return all(getattr(old, name) == getattr(new, name) for name in (
        "status", "fencing_token", "lease_holder", "holder_session", "last_progress_at", "next_checkpoint_at",
        "waiting_until", "waiting_decision_owner"))


def _reminder_text(sent: list[Reminder], now: datetime) -> str:
    if len(sent) == 1:
        return f"Сторож: {sent[0].action.text} ({sent[0].row.task_id})"
    row = sent[0].row
    cards = "\n".join(
        f"- {one.row.task_id}: {humanize(now - datetime.fromisoformat(one.action.data['checkpoint']))} назад" for one in sent)
    return (f"Сторож: {row.holder_session or row.lease_holder}, срок обновления прошёл по карточкам:\n{cards}\n"
            "Запишите прогресс в каждой или укажите, какая нужна помощь.")


async def _note(s: AsyncSession, one: Reminder) -> Reminder | None:
    """Событие в карточке. None: с момента прохода она изменилась, или её уже спросили."""
    row = await s.get(RoomTaskRow, (one.row.room, one.row.task_id), with_for_update={"skip_locked": True})
    if (row is None or not _same_silence(one.row, row)
            or one.action.data["checkpoint"] in (await _context(s, row))[3]):
        return None
    await record_event(s, room=row.room, task_id=row.task_id, kind=one.action.kind,
                       fencing_token=row.fencing_token, text=one.action.text, data=one.action.data,
                       source_kind=SERVICE)
    return Reminder(row, one.action)


async def _remind(group: list[Reminder], now: datetime, errors: list[str]) -> list[tuple[str, str, str]]:
    """Одно сообщение сессии и событие в каждой карточке, в одной транзакции. Сбойная карточка ждёт следующего прохода."""
    sent: list[Reminder] = []
    async with get_session() as s:
        for one in sorted(group, key=lambda one: one.row.task_id):
            try:
                async with s.begin_nested():
                    noted = await _note(s, one)
            except Exception as e:
                errors.append(_failed(one.row.room, one.row.task_id, e))
                continue
            if noted:
                sent.append(noted)
        if sent:
            first = sent[0].row
            await add_message(s, room=first.room, message_id=f"watchdog-{uuid.uuid4().hex[:16]}", from_agent=AGENT,
                              to_agent=first.lease_holder, task_id=first.task_id, body=_reminder_text(sent, now),
                              status="request")
    return [(one.row.room, one.row.task_id, one.action.kind) for one in sent]


def _failed(room: str, cards: str, e: Exception) -> str:
    log.warning("watchdog: reminder about %s/%s failed: %s", room, cards, e)
    return f"{room}/{cards}: {type(e).__name__}: {e}"


async def _remind_sessions(reminders: list[Reminder], now: datetime) -> tuple[list[tuple[str, str, str]], list[str]]:
    """По сообщению на сессию, о личных карточках отдельно: их сообщение видно не всем. Сбой одной сессии не мешает другим."""
    groups: dict[tuple[str | bool | None, ...], list[Reminder]] = {}
    for one in reminders:
        row = one.row
        key = (row.room, row.lease_holder, row.holder_session or row.holder_instance, is_personal(row))
        groups.setdefault(key, []).append(one)
    done: list[tuple[str, str, str]] = []
    errors: list[str] = []
    for group in groups.values():
        try:
            done += await _remind(group, now, errors)
        except Exception as e:
            errors.append(_failed(group[0].row.room, ", ".join(one.row.task_id for one in group), e))
    return done, errors


async def _return_answer(s: AsyncSession, row: RoomTaskRow, att: Attention, now: datetime) -> list[Action]:
    """Держатель пропал после ответа владельца: ответ уходит следующему исполнителю вместе с карточкой."""
    if (row.lease_until is not None and row.lease_until > now or att.owner_paused
            or owner_wait(row) or row.recovery_hold or await attestation_for(s, row.room, row.task_id)
            or not await requeue_answered(s, row)):
        return []
    return [Action("unblocked", att.label_ru)]


async def _free_expired(s: AsyncSession, row: RoomTaskRow, att: Attention,
                        now: datetime) -> list[Action]:
    """Самоподбор: срок держателя вышел, и карточка снова свободна. Никого не зовём."""
    if (row.lease_until is not None and row.lease_until > now or att.owner_paused
            or owner_wait(row) or row.recovery_hold or _unconfirmed_voice(row.refs)
            or await under_review(s, row) or await attestation_for(s, row.room, row.task_id)):
        return []
    if att.state != LEASE_EXPIRED:
        return []
    freed = Action("lease_expired", f"срок {row.lease_holder} вышел, карточка снова свободна",
                   {"holder": row.lease_holder, "freed": True}, reopen=True)
    await _apply(s, row, freed, now)
    clear_holder_wait(row)
    return [freed]


async def check_task(room: str, task_id: str, now: datetime,
                     reminders: list[Reminder] | None = None) -> list[Action]:
    """С `reminders` запрос держателю не уходит сразу: он попадает в список для общего сообщения сессии."""
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (room, task_id), with_for_update=True)
        if row is None or row.status not in (*CANDIDATE_STATUSES, "blocked"):
            return []
        att = (await attention_map(s, [row], now))[(room, task_id)]
        if att.state == ANSWERED and row.lease_holder != VOICE_DISPATCHER:
            return await _return_answer(s, row, att, now)
        if row.status not in CANDIDATE_STATUSES or not row.lease_holder:
            return []
        own = is_self_pickup(row.project) and row.lease_holder != VOICE_DISPATCHER
        if own and att.state not in (IN_PROGRESS, STALE_PROGRESS):
            return await _free_expired(s, row, att, now)
        claimed, batch, expired, notices = await _context(s, row)
        if (batch and att.state in (IN_PROGRESS, STALE_PROGRESS)
                and (claimed := await batch_claims.turn(s, row, batch, now)) is None):
            return []
        actions = decide(row, att, now=now, claimed_at=claimed, expired_seen=expired,
                         notices=notices, escalate=not own)
        if actions and (att.owner_paused or await under_review(s, row)
                        or await attestation_for(s, room, task_id)):
            return []
        if reminders is not None and (asked := [a for a in actions if a.notify]):
            reminders += [Reminder(row, a) for a in asked]
            return []
        for a in actions:
            await _apply(s, row, a, now)
        return actions


async def write_state(error: str | None, now: datetime) -> None:
    async with get_session() as s:
        row = await s.get(WatchdogStateRow, STATE_NAME)
        if row is None:
            row = WatchdogStateRow(name=STATE_NAME)
            s.add(row)
        row.last_run_at, row.last_error = now, error


async def save_state(error: str | None, now: datetime) -> None:
    """Сбой записи состояния логируется и не обрывает цикл: следующий проход повторит."""
    try:
        await write_state(error, now)
    except Exception:
        log.warning("watchdog: cannot write watchdog_state (error=%r)", error, exc_info=True)


async def run_once(now: datetime | None = None) -> dict[str, Any]:
    """Один проход. Ошибка задачи пишется в last_error и не останавливает остальные."""
    now = now or utc_naive_now()
    errors: list[str] = []
    done: list[tuple[str, str, str]] = []
    reminders: list[Reminder] = []
    try:
        async with get_session() as s:
            ids = await _candidates(s, now)
    except Exception as e:
        log.warning("watchdog: cannot list tasks: %s", e)
        await save_state(f"{type(e).__name__}: {e}"[:500], now)
        return {"checked": 0, "actions": [], "error": str(e)}
    for room, task_id in ids:
        try:
            done += [(room, task_id, a.kind) for a in await check_task(room, task_id, now, reminders)]
        except Exception as e:
            log.warning("watchdog: task %s/%s failed: %s", room, task_id, e)
            errors.append(f"{room}/{task_id}: {type(e).__name__}: {e}")
    asked, failed = await _remind_sessions(reminders, now)
    done += asked
    errors += failed
    await save_state("; ".join(errors)[:500] or None, now)
    return {"checked": len(ids), "actions": done, "error": errors[0] if errors else None}
