"""Слежение за срочными просьбами: принята, ждёт, закрыта. Итог отправляет `result_sender`.

Любой конец просьбы даёт владельцу одно сообщение. Молча закрывается только то, что он сам
отменил или назвал чужим, и просьба, на которую ему уже ответили."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.redact import redact_secrets
from vera_shared.room.jira_only import JIRA_NOTICE
from vera_shared.room.office_report import task_link
from vera_shared.room.owner_actions import OWNER_AGENT
from vera_shared.telegram_send import Send
from vera_shared.voice_help.delivery_claim import KEY
from vera_shared.voice_help.hold import (
    awaits_owner,
    became_work,
    is_confirmed,
    lift_hold,
    take_details,
)
from vera_shared.voice_help.owner_notice import queue_notice
from vera_shared.voice_help.policy import ESCALATE_AFTER, help_room, source_trusted
from vera_shared.voice_help.queue_state import (
    RETURNED_FOR,
    SEEN_AT,
    STALLED,
    STALLED_FOR,
    STALLED_FROM,
    WAIT_FROM,
    WAIT_ROUND,
    Watched,
    load_help,
    mark_escalated,
    mark_holder_lost,
    mark_returned,
    mark_seen,
    mark_stalled,
    mark_taken,
    resume_stalled,
    watched_help,
)
from vera_shared.voice_help.result_delivery import (
    REPEAT_AT,
    cancel_help,
    review_result,
    stale_result_claim,
)
from vera_shared.voice_help.result_state import ERROR, PENDING, UNKNOWN, task_ending
from vera_shared.voice_help.return_card import (
    last_owner_answer,
    return_to_agents,
    waits_for_executor,
    waits_for_owner,
)
from vera_shared.voice_help.room_intake import escalate, normal_action
from vera_shared.voice_help.send_policy import MAX_RESULT_AGE, due, stamp
from vera_shared.voice_help.tracking import (
    CLOSED,
    ESCALATE,
    FINAL_TASK_STATUSES,
    LOST,
    TAKEN,
    next_step,
    task_holder,
)

from bot_telegram.result_sender import deliver_result, result_unknown, send_final
from bot_telegram.voice_texts import request_line

log = logging.getLogger(__name__)

GONE_TEXT = "Просьбу не выполнила: её карточка пропала. Повтори, если ещё нужно."
CANCELLED_TEXT = "Просьбу отменили, она не выполнена"
STALLED_TEXT = "По голосовой просьбе сутки нет движения. Итог пришлю, когда он появится."
WAITING_TEXT = "По голосовой просьбе жду твоего ответа. Ответь, и работа продолжится."
NOT_TAKEN_TEXT = ("После твоего ответа за голосовую просьбу никто не взялся. Я вернула её агентам, за сутки "
                  "это не помогло. Итог пришлю, когда он появится.")
RETURNED = "returned"
REASON_CHARS = 300

#: Просьбу, которая двигалась только что, проверяем на каждом проходе.
FRESH = timedelta(seconds=30)
#: Дальше пауза — десятая часть простоя: через минуту 6 с, через пять минут 30 с, с десяти минут — минута.
#: Новая просьба и любое движение (ответ исполнителя, итог) меняют `Watched.mark` и проверяются сразу.
PAUSE_SHARE, PAUSE_MAX = 10, timedelta(minutes=1)
#: После сбоя ждать полную паузу нельзя: могла сорваться отправка готового итога.
RETRY_PAUSE = timedelta(seconds=30)
STALL_AFTER = timedelta(hours=24)


@dataclass(frozen=True)
class _Check:
    mark: tuple[object, ...]
    at: datetime
    next_at: datetime


#: Только расписание проверок. Пустое после перезапуска: первый проход проверит всех.
_checks: dict[str, _Check] = {}


def check_pause(idle: timedelta) -> timedelta:
    return timedelta(0) if idle < FRESH else min(idle / PAUSE_SHARE, PAUSE_MAX)


def _is_due(item: Watched, now: datetime) -> bool:
    last = _checks.get(item.command_id)
    return last is None or last.mark != item.mark or not last.at <= now < last.next_at


def _plan(item: Watched, now: datetime, *, failed: bool = False) -> None:
    pause = check_pause(now - item.moved_at)
    next_at = now + (min(pause, RETRY_PAUSE) if failed else pause)
    if not failed and item.wake_at is not None and item.wake_at > now:
        next_at = item.wake_at
    _checks[item.command_id] = _Check(item.mark, now, next_at)


async def tell_cancelled(row: VoiceCommandRow, now: datetime) -> None:
    """Просьбу закрыл не владелец: сказать об этом и почему. Своя отмена в сообщении не нуждается."""
    ending = await task_ending(help_room(), row.task_id or "")
    if ending is not None and (ending.agent == OWNER_AGENT or ending.reason == "owner_denied_source"
                               or now - ending.at > MAX_RESULT_AGE):
        return
    # Причина пересказывает просьбу: у неподтверждённого источника её не показываем.
    reason = " ".join(redact_secrets(ending.reason or ending.text).split())[:REASON_CHARS].rstrip(". ") \
        if ending is not None and source_trusted(row.confidence, row.source) else ""
    await queue_notice(row.command_id, CANCELLED_TEXT + (f": {reason}" if reason else "")
                       + ". Повтори, если ещё нужно." + request_line(row), now)


async def track_help(send: Send, now: datetime) -> int:
    """Один проход по открытым срочным задачам. → сколько шагов сделано.

    Что сдвинулось, видно одним запросом; целиком читаются только те, кого пора проверить."""
    steps = 0
    watched = {item.command_id: item for item in await watched_help()}
    for gone in _checks.keys() - watched.keys():
        del _checks[gone]
    ready = [command_id for command_id, item in watched.items() if _is_due(item, now)]
    for row in await load_help(ready) if ready else []:
        item = watched[row.command_id]
        _plan(item, now)
        try:
            step = await _track_one(send, row, now, now - item.moved_at)
        except Exception as e:
            _plan(item, now, failed=True)
            # Одна задача со сбоем не останавливает слежение за остальными.
            log.warning("help-worker: %s не обработан (%s) — повторю",
                        row.command_id, type(e).__name__)
            continue
        if step is None:
            continue
        log.info("help-worker: %s → %s", row.command_id, step)
        steps += 1
    return steps


async def _stall(row: VoiceCommandRow, now: datetime) -> str | None:
    """Сутки без движения: сказать один раз и больше не проверять. Застывшие до слежения — молча.

    После каждого ответа владельца отсчёт свой: сначала карточка возвращается агентам, слово ему — если не помогло."""
    source, room, task_id, state = row.source or {}, help_room(), row.task_id or "", row.help_state or ""
    answer = await last_owner_answer(room, task_id)
    if SEEN_AT in source and (STALLED_FROM not in source or source.get(STALLED_FOR, 0) != answer):
        text = STALLED_TEXT
        if await waits_for_owner(room, task_id):
            text = WAITING_TEXT
        elif answer and source.get(RETURNED_FOR) == answer:
            text = NOT_TAKEN_TEXT
        elif answer and await return_to_agents(room, task_id, answer):
            return RETURNED if await mark_returned(row.command_id, state, now, answer) else None
        if not await queue_notice(row.command_id, f"{text}{request_line(row)}\n{task_link(task_id, room)}", now):
            log.warning("help-worker: %s, сообщение о простое не поставлено: по команде уже есть другое", row.command_id)
    return STALLED if await mark_stalled(row.command_id, state, now, answer) else None


async def _track_one(send: Send, row: VoiceCommandRow, now: datetime, idle: timedelta) -> str | None:
    if row.help_state == STALLED:
        # Карточка сдвинулась: следующий проход обработает ответ владельца или итог как обычно.
        await resume_stalled(row.command_id, (row.source or {}).get(STALLED_FROM) or "taken", now)
        return None
    delivery = (row.source or {}).get(KEY, {})
    if row.help_state == UNKNOWN and not due((row.source or {}).get(REPEAT_AT), now):
        return None
    if delivery.get("owner") == "brain" and delivery.get("state") != "error":
        await review_result(row.command_id, "legacy_brain_final", now)
        return None
    if row.help_state == PENDING:
        if not stale_result_claim(row, now):
            return None
        await result_unknown(row.command_id, "stale reservation", now, delivery.get("at"))
        return UNKNOWN
    if await became_work(help_room(), row.task_id or ""):
        return CLOSED if await send_final(send, row, JIRA_NOTICE, JIRA_NOTICE, now) else None
    if row.instruction and await lift_hold(
            help_room(), row.task_id, normal_action(redact_secrets(row.instruction), reference_at=row.created_at)):
        log.info("help-worker: %s источник подтверждён владельцем", row.command_id)
    if await take_details(help_room(), row.task_id):
        log.info("help-worker: %s владелец уточнил поручение", row.command_id)
    holder, status = await task_holder(help_room(), row.task_id)
    source = row.source or {}
    # Ожидание исполнителя: с открытия или с момента, когда взявший пропал.
    elapsed = now - (stamp(source.get(WAIT_FROM)) or row.task_opened_at or now)
    wait_round = int(source.get(WAIT_ROUND) or 0)
    # Без держателя сданная работа выглядит так же, как пропажа. Пропажа и повышение срочности после возврата —
    # только когда карточка снова ждёт исполнителя; первое ожидание от открытия ведётся как прежде.
    free = True
    if holder is None and status is not None and status not in FINAL_TASK_STATUSES and (
            row.help_state == "taken"
            or wait_round and row.help_state == "opened" and elapsed >= ESCALATE_AFTER):
        free = await waits_for_executor(help_room(), row.task_id or "")
    step = next_step(row.help_state, elapsed, holder, status, free=free)
    if step != CLOSED and row.help_state != UNKNOWN:
        if idle >= STALL_AFTER:
            return await _stall(row, now)
        if SEEN_AT not in source:
            await mark_seen(row.command_id, row.help_state or "", now)
    if step == LOST:
        # Владельцу не пишем: исполнителя снова ищет комната, повышение срочности — раз на это ожидание.
        return LOST if await mark_holder_lost(row.command_id, now, wait_round + 1) else None
    if step != CLOSED and row.help_state in ("taken", ERROR, UNKNOWN):
        return None  # Принятие уже отмечено; ждём только итог.
    if step == TAKEN and holder:
        # Исполнитель виден в Офисе; не прерываем владельца служебным статусом.
        await mark_taken(row.command_id, holder, now)
    elif step == ESCALATE:
        if await awaits_owner(help_room(), row.task_id):
            return None
        await escalate(task_id=row.task_id, wait_round=wait_round)
        await mark_escalated(row.command_id, now)
    elif step == CLOSED:
        if status == "done":
            if not await deliver_result(send, row, now):
                return None
        elif status == "cancelled":
            await tell_cancelled(row, now)
            if not await cancel_help(row.command_id, row.help_state, now):
                await review_result(row.command_id, "execution_ended_without_delivery", now)
        else:
            if row.task_opened_at is None or now - row.task_opened_at <= MAX_RESULT_AGE:
                await queue_notice(row.command_id, GONE_TEXT + request_line(row), now)
            await review_result(row.command_id, "execution_ended_without_delivery", now)
    return step


ASSIGNED, OFFERED, ESCALATING, FAILED, EXECUTOR_FINAL = (
    "assigned", "offered", "escalating", "failed", "executor_final")


async def failure_route(row: VoiceCommandRow) -> tuple[str, str]:
    """Что сказать владельцу, когда мозг не ответил. → (маршрут, агент).

    Честное «не смогла» — только когда задачи нет, она закрыта/заблокирована или
    держится без подтверждённого источника (полномочий нет).
    """
    if not row.task_id:
        return FAILED, ""
    holder, status = await task_holder(help_room(), row.task_id)
    if status == "done" or (row.source or {}).get("delivery", {}).get("owner") == "executor" \
            or row.help_state in (PENDING, UNKNOWN, ERROR):
        # исполнитель довёл задачу: его финал зарезервирован, в пути, доставлен или
        # неясен — «не смогла» было бы ложью
        return EXECUTOR_FINAL, ""
    if status is None or status in FINAL_TASK_STATUSES or status == "blocked":
        return FAILED, ""
    async with get_session() as s:
        task = await s.get(RoomTaskRow, (help_room(), row.task_id))
    if task is None or not (source_trusted(row.confidence, row.source)
                            or is_confirmed(task.refs)):
        return FAILED, ""
    if holder:
        return ASSIGNED, holder
    if task.pending_handoff_to:
        return OFFERED, task.pending_handoff_to
    return ESCALATING, ""
