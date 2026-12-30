"""Диспетчер офиса: сообщает получателю, что в комнате ждёт задача проекта Vera.

Без LLM и без текста задачи сверх очищенного заголовка. Успешный `room_post` —
НЕ квитанция: он лишь кладёт сообщение в комнату. Квитанция доставки — ответ
получателя на именно это сообщение: `room_post(status="ack",
in_reply_to="dispatch-<task_id>")`. Она отдельна от квитанции исполнения
(`done`/`blocked` по задаче, другое сообщение и статус) и ею не считается.

Шаги: claim от имени `vera` → `room_post` (id `dispatch-<task_id>`, повтор того же
— дубль) → задача остаётся за `vera` в `room_task_wait` до срока (refs:
`dispatched`, `dispatch_attempts`, `dispatch_next_at`). Пришла квитанция — штатная
передача `handoff.offer(vera → получатель)`: аренда `vera` живёт, пока получатель не
сделает `handoff_accept` (ref `handoff_offered`). Предложение не принято к сроку или
отклонено — `handoff.cancel`, задача остаётся за `vera`, повтор с той же паузой
(ref `offer_retry`). Не пришла квитанция к сроку — повтор того же сообщения с
экспоненциальной паузой и джиттером; после `MAX_ATTEMPTS` (общий счётчик доставки и
предложений) — release в `blocked` (задача видна, не потеряна). Задача под аттестацией
передаче не подлежит: для неё прежний release в `open` (её берёт только `dot`). Сбой самого поста считается
попыткой так же. Упал процесс — состояние в refs и в аренде, следующий проход
продолжит без дублей.

Здесь — проход и выбор шага по ожидающей карточке. Части: `dispatch_state` (refs,
сроки), `dispatch_delivery` (пост и квитанции), `dispatch_handoff` (передача, резерв).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from contextlib import suppress
from typing import Any

from sqlalchemy import text
from vera_shared.db.engine import allow_longer, get_session
from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import queue_list, task_queue, tasks
from vera_shared.room.source_kind import SERVICE, writing_as
from vera_shared.timeutil import parse_iso_naive, utc_naive_now
from vera_shared.voice_help.policy import AGENT, DEFAULT_PROJECT, help_room

from bot_telegram import dispatch_wake
from bot_telegram.dispatch_delivery import (
    _attempt,
    _delivered,
    _fast_public_voice,
    _newest_reply,
    _retry_or_block,
)
from bot_telegram.dispatch_handoff import (
    _offer,
    _offer_lapsed,
    _settle_fallback,
    _switch_to_voice_fallback,
)
from bot_telegram.dispatch_state import (
    ATTEMPTS_PREFIX,
    DISPATCHED_PREFIX,
    LEASE_S,
    NEXT_AT_PREFIX,
    OFFER_RETRY_PREFIX,
    OFFERED_PREFIX,
    OWNER_OFFICE_REF,
    PASS_IDLE_S,
    REPLY_SEEN_PREFIX,
    _is_fallback,
    _ref_value,
    _with,
)

log = logging.getLogger(__name__)


async def _settle(task: dict[str, Any]) -> bool:
    """Задача уже в ожидании квитанции или приёма. True — что-то сделано."""
    if _is_fallback(task):
        return await _settle_fallback(task)
    room, task_id, token = task["room"], task["task_id"], task["fencing_token"]
    due = parse_iso_naive(_ref_value(task["refs"], NEXT_AT_PREFIX) or "1970-01-01")
    if _ref_value(task["refs"], OFFERED_PREFIX):
        if task.get("pending_handoff_to") and utc_naive_now() < due:
            return False
        return await _offer_lapsed(task)
    retry_wait = _ref_value(task["refs"], OFFER_RETRY_PREFIX) and utc_naive_now() < due
    if (_ref_value(task["refs"], DISPATCHED_PREFIX) and not retry_wait
            and await _delivered(task)):
        # Only a receipt that led to an offer is used. One that comes later, even while NBU is asked, gets its own.
        if used := await _newest_reply(task):
            task = {**task, "refs": _with(task["refs"], REPLY_SEEN_PREFIX, str(used[0]))}
        return await _offer(task)
    # Return only our own unanswered fallback. Never recall a real handoff or an ACK.
    if (task.get("project") == DEFAULT_PROJECT and task.get("responsible") == SERVER_DISPATCHER
            and task.get("auto_pickup") and not task.get("pending_handoff_to")
            and not task.get("holder_session") and not _ref_value(task["refs"], OFFER_RETRY_PREFIX)
            and _ref_value(task["refs"], DISPATCHED_PREFIX) == f"dispatch-{task_id}"
            and (task.get("waiting_reason") or "").startswith("квитанция доставки,")):
        async with get_session() as db:
            office = await db.get(RoomTaskOriginRow, (room, task_id)) is not None
        if office:
            await tasks.release(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                                status="open", keep_wait=False)
            return True
    # A verified public voice command should not spend an hour waiting for the same unavailable Dot.
    # Already waiting legacy cards with repeated misses also switch on the first pass after deployment.
    attempts = int(_ref_value(task["refs"], ATTEMPTS_PREFIX) or 0)
    if (attempts > 1 or utc_naive_now() >= due) and await _fast_public_voice(task):
        return await _switch_to_voice_fallback(task)
    return await _retry_or_block(task)


async def _pending() -> list[dict[str, Any]]:
    return [t for t in await queue_list.held_by(room=help_room(), agent=AGENT)
            if t["status"] == "in_progress" and _ref_value(t["refs"], NEXT_AT_PREFIX)]


async def _settle_pending() -> bool:
    for pending in await _pending():
        try:
            # claim своего: живая аренда — heartbeat, истёкшая — новый токен
            task = await tasks.claim(room=pending["room"], task_id=pending["task_id"],
                                     agent=AGENT, lease_seconds=LEASE_S)
            if await _settle(task):
                return True
        except (tasks.StaleLease, tasks.TaskBusy) as e:  # в т.ч. отказ ворот B1 (пауза, вопрос)
            log.warning("dispatcher: аренда %s потеряна — пропускаю (%s)", pending["task_id"], e)
    return False


async def dispatch_one() -> bool:
    """Одна единица работы: квитанция/повтор по ожидающей или новая задача. False — пусто."""
    with writing_as(SERVICE):
        # Vera's lease uses the same service principal in every replica; serialize the
        # ACK/offer versus fallback decision so two passes cannot select different recipients.
        async with get_session() as db:
            if db.bind.dialect.name == "postgresql":
                key = int.from_bytes(hashlib.sha256(f"voice-dispatch:{help_room()}".encode()).digest()[:8],
                                     signed=True)
                if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}):
                    log.debug("voice dispatcher: advisory lock busy")
                    return False
                # The pass works in other sessions, and losing this one would release the key early.
                await allow_longer(db, idle_s=PASS_IDLE_S)
            return await _dispatch_one()


async def _dispatch_one() -> bool:
    started = time.monotonic()
    settled = await _settle_pending()
    elapsed = time.monotonic() - started
    if elapsed >= 5:
        log.warning("voice dispatcher: settling pending took %.2fs", elapsed)
    task = await task_queue.next_task(
        room=help_room(), agent=AGENT, project="Veranda", lease_seconds=LEASE_S,
        session=None, account=None, skip_ref_prefix=DISPATCHED_PREFIX,
        required_ref=OWNER_OFFICE_REF, created_by="veranda_bot", relay=True)
    if task is None:
        task = await task_queue.next_task(
            room=help_room(), agent=AGENT, project=DEFAULT_PROJECT, lease_seconds=LEASE_S,
            # Only voice-help cards. Agent cards go to their own responsible through the
            # Office delivery; leasing them here pinged dot and blocked them after an hour.
            session=None, account=None, skip_ref_prefix=DISPATCHED_PREFIX, created_by=AGENT,
            skip_origin=("office_dashboard", "vera-inbox-"), skip_office_intake=True, relay=True)
    if task is None:
        return settled
    try:
        await _attempt(task)
    except tasks.StaleLease:
        log.warning("dispatcher: аренда %s потеряна — пропускаю", task["task_id"])
    return True


async def run_forever(owner_id: int) -> None:
    if owner_id == 0:
        log.error("dispatcher: OWNER_TELEGRAM_ID is missing; dispatch disabled")
        return
    async with asyncio.TaskGroup() as group:
        group.create_task(dispatch_wake.listen())
        while True:
            dispatch_wake.ready.clear()
            try:
                await dispatch_one()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("dispatcher: pass failed")
            with suppress(TimeoutError):
                await asyncio.wait_for(dispatch_wake.ready.wait(), timeout=2)
