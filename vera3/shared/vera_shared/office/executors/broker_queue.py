"""Очередь самоподбора серверного исполнителя: какие карточки свободны и почему карточка не подошла.

Причину пишет одна строка журнала на каждую смену, без уведомлений. Предел доработок — ещё и одно
сообщение координатору."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.executors.broker_alerts import post_alert
from vera_shared.office.executors.broker_marks import has_live_mark
from vera_shared.office.executors.broker_return_kinds import REWORK_LIMIT
from vera_shared.office.executors.broker_return_state import OVER_LIMIT, PickupReturns
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.office.self_pickup import in_self_pickup
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.personal import is_personal
from vera_shared.room.queue_checks import _deps_done
from vera_shared.room.review_guard import review_condition, under_review
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)

#: (исполнитель, комната, карточка) → последняя причина: строка не повторяется каждый такт
_SAID: dict[tuple[str, str, str], str] = {}
SAID_MAX = 5000
IN_REVIEW = "на проверке или уже принята"


def one_line(text: object) -> str:
    return " ".join(str(text).split())[:300]


def _held_back(row: Any, now: datetime, free: frozenset[str]) -> str | None:
    """Почему свободную карточку не проверяют подробно."""
    if row.recovery_hold:
        return "ждёт решения владельца после восстановления"
    if row.pending_handoff_to:
        return "передаётся другому исполнителю"
    if row.waiting_until and row.waiting_until > now:
        return f"ждёт до {row.waiting_until:%d.%m %H:%M} UTC"
    if not row.auto_pickup:
        return "автоподбор выключен"
    # каталог проекта может быть занят прежним прогоном самой карточки: её это не останавливает
    if not row.running and project_key_or_none(row.project) not in free:
        return "каталог проекта занят"
    return None


async def candidates(s: AsyncSession, principal: str, room: str, granted: frozenset[str],
                     free: frozenset[str]) -> dict[str, bool]:
    """Свободные карточки проектов исполнителя по порядку очереди: номер → личная ли она."""
    task, now = RoomTaskRow, utc_naive_now()
    rows = await s.execute(select(
        task.task_id, task.project, task.personal, task.auto_pickup, task.recovery_hold,
        task.pending_handoff_to, task.waiting_until, has_live_mark().label("running"),
        review_condition().label("review"),
    ).where(
        task.room == room, task.status == "open", in_self_pickup(task.project),
        or_(task.lease_until.is_(None), task.lease_until <= now),
    ).order_by(task.priority, task.created_at, task.task_id))
    found: dict[str, bool] = {}
    for row in rows.all():
        if project_key_or_none(row.project) not in granted:
            continue
        why = _held_back(row, now, free)
        if why is None and row.review and not (await pickup_returns(s, room, row.task_id)).rework:
            why = IN_REVIEW
        if why is None:
            found[row.task_id] = is_personal(row)
        elif not is_personal(row):  # номер личной карточки в журнал не пишется
            _say(principal, room, row.task_id, why)
    return found


async def withheld(s: AsyncSession, task: RoomTaskRow, now: datetime, agent: str,
                   past: PickupReturns) -> str | None:
    """Почему комната карточку сейчас не выдаёт; None — выдаёт. Принятую ОТК
    карточку комната прячет; явный возврат снимает только этот запрет, остальные те же, что в task_queue."""
    if await offers_repo.can_receive_offer(s, task, now, agent):
        return None
    if (task.status != "open" or not task.auto_pickup or task.pending_handoff_to
            or (task.waiting_until and task.waiting_until > now)
            or (task.lease_holder and task.lease_until and task.lease_until > now)):
        return "карточка уже не свободна"
    if not past.rework and await under_review(s, task):
        return IN_REVIEW
    if _unconfirmed_voice(task.refs) or await attestation_for(s, task.room, task.task_id):
        return "ждёт подтверждения"
    if not await _deps_done(s, task):
        return "ждёт другие карточки"
    if gate := await check_new_lease(s, task, now, agent=agent, via="next", broker_offer=True):
        return one_line(gate.message)
    return None if past.rework else "карточка сейчас не выдаётся"


def _say(principal: str, room: str, task_id: str, why: str) -> bool:
    """True — причина новая, и строка записана."""
    key = (principal, room, task_id)
    if _SAID.get(key) == why:
        return False
    if len(_SAID) >= SAID_MAX:
        _SAID.clear()
    _SAID[key] = why
    log.info("%s не берёт карточку %s: %s", principal, task_id, why)
    return True


def forget(principal: str, room: str, task_id: str) -> None:
    _SAID.pop((principal, room, task_id), None)


async def _hand_to_coordinator(principal: str, room: str, task_id: str) -> bool:
    """Одно сообщение координатору на карточку и номер доработки.
    False — сообщения нет, следующий такт попробует снова."""
    async with get_session() as s:
        past = await pickup_returns(s, room, task_id)
    return await post_alert(
        f"broker-reworks:{room}:{task_id}:{past.reworks}", principal,
        f"Карточка {task_id} вернулась на доработку уже {past.reworks}-й раз. Больше {REWORK_LIMIT} "
        "доработок серверные исполнители сами не берут, чтобы не ходить по кругу. Последняя сдача: "
        f"{past.handed.line if past.handed else 'ветка не записана'}. Последние замечания: "
        f"{one_line(past.remarks[-1]) if past.remarks else 'не записаны'} Решите, кто её доведёт: "
        "другой исполнитель, человек, или задачу нужно переписать.",
        room=room, task_id=task_id)


async def explain(principal: str, room: str, task_id: str, why: str) -> None:
    if (_say(principal, room, task_id, why) and why == OVER_LIMIT
            and not await _hand_to_coordinator(principal, room, task_id)):
        forget(principal, room, task_id)
