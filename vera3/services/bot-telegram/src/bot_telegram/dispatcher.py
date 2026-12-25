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
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
from datetime import timedelta
from typing import Any

from sqlalchemy import text
from vera_shared.backoff import exp_backoff
from vera_shared.db.engine import allow_longer, get_session
from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.owner_routing import verified_office_origin
from vera_shared.redact import redact_secrets
from vera_shared.room import handoff, task_queue, task_wait, tasks
from vera_shared.room.messages import has_reply, latest_reply, post_message
from vera_shared.room.source_kind import SERVICE, writing_as
from vera_shared.timeutil import parse_iso_naive, utc_naive_now
from vera_shared.voice_help.attest_state import is_attested
from vera_shared.voice_help.nbu_rate import nbu_public_rate
from vera_shared.voice_help.policy import (
    AGENT,
    DEFAULT_PROJECT,
    ESCALATE_TO,
    RESULT_RECIPIENT_REF,
    VOICE_FALLBACK_REF,
    VOICE_FALLBACK_TO,
    VOICE_RECEIPT_WAIT_S,
    attest_recipient_blocked,
    can_fallback_public_voice,
    help_room,
    voice_dispatch_id,
    voice_dispatches,
)

log = logging.getLogger(__name__)

DISPATCHED_PREFIX = "dispatched:"
ATTEMPTS_PREFIX = "dispatch_attempts:"
NEXT_AT_PREFIX = "dispatch_next_at:"
OWNER_OFFICE_REF = "owner_dispatch: dot"
OFFERED_PREFIX = "handoff_offered:"
OFFER_ID_PREFIX = "handoff_offer_id:"
OFFER_RETRY_PREFIX = "offer_retry:"
REPLY_SEEN_PREFIX = "voice_reply_seen:"
RECIPIENT_PREFIX = RESULT_RECIPIENT_REF.split(":")[0] + ":"
MAX_ATTEMPTS = 3
LEASE_S = 60
PASS_IDLE_S = 300  # замок прохода держит своя транзакция, пока карточки доставляются в других
RECEIPT_WAIT_S = 600  # срок первой квитанции; дальше удваивается
# Больше часа: Duet обходит комнату раз в час, DOT раз в 10 минут. Столько же ждут без резерва (10+20+40 минут).
FALLBACK_WAIT_S = 4200
JITTER = 0.2
TITLE_CHARS = 120
BLOCKED_NOTE = "получатель не подтвердил получение"
OFFER_BLOCKED_NOTE = "получатель не принял передачу задачи"
ATTEST_BLOCKED_NOTE = ("подтверждение через dot разрешает результат только владельцу; "
                       "получатель результата другой")
UNVERIFIED_OFFICE_NOTE = "маршрут Office не подтверждён сохранённым origin"
_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")


def _ref_value(refs: list[dict[str, Any]], prefix: str) -> str | None:
    for r in refs:
        ref = str(r.get("ref", ""))
        if ref.startswith(prefix):
            return ref[len(prefix):].strip()
    return None


def recipient_of(refs: list[dict[str, Any]]) -> str:
    name = (_ref_value(refs, RECIPIENT_PREFIX) or "").lower()
    return name if _NAME.match(name) else ESCALATE_TO


def _is_fallback(task: dict[str, Any]) -> bool:
    return any(r.get("ref") == VOICE_FALLBACK_REF for r in task["refs"])


def _dispatch_recipient(task: dict[str, Any]) -> str:
    return VOICE_FALLBACK_TO if _is_fallback(task) else recipient_of(task["refs"])


async def _fast_public_voice(task: dict[str, Any]) -> bool:
    """A stored, trusted owner voice command, not just an editable reference on a card."""
    task_id = task["task_id"]
    if (task.get("created_by") != AGENT or task.get("project") != DEFAULT_PROJECT
            or task.get("priority") != 0 or not task.get("auto_pickup")
            or not task_id.startswith("help-vc-")
            or await is_attested(task["room"], task_id)):
        return False
    command_id = task_id.removeprefix("help-")
    async with get_session() as db:
        cmd = await db.get(VoiceCommandRow, command_id)
        return bool(cmd and cmd.kind == "command" and cmd.task_id == task_id and can_fallback_public_voice(
            instruction=cmd.instruction, confidence=cmd.confidence, source=cmd.source,
            refs=task["refs"], command_id=command_id))


def dispatch_body(task: dict[str, Any]) -> str:
    title = redact_secrets(task.get("title") or "")[:TITLE_CHARS]
    return (f"Задача {task['task_id']} ждёт исполнителя "
            f"(origin: {task['created_by']}, проект {task.get('project')}). {title}").strip()


def fallback_body(task: dict[str, Any]) -> str:
    return (f"{dispatch_body(task)}\nDOT не ответил на срочный голосовой вопрос. Принять: "
            f"room_task_handoff_accept(task_id=\"{task['task_id']}\", receive_voice_dispatch=true).")


def _with(refs: list[dict[str, Any]], prefix: str, value: str) -> list[dict[str, Any]]:
    kept = [r for r in refs if not str(r.get("ref", "")).startswith(prefix)]
    return [*kept, {"kind": "source", "ref": f"{prefix} {value}"}]


def _without(refs: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    return [r for r in refs if not str(r.get("ref", "")).startswith(prefix)]


async def _post(task: dict[str, Any]) -> str:
    message_id = voice_dispatch_id(task["task_id"], fallback=_is_fallback(task))
    await post_message(room=task["room"], message_id=message_id, from_agent=AGENT,
                       to_agent=_dispatch_recipient(task), task_id=task["task_id"],
                       status="request", body=(fallback_body if _is_fallback(task) else dispatch_body)(task))
    return message_id


def backoff_s(attempt: int, wait_s: int = RECEIPT_WAIT_S) -> int:
    return int(exp_backoff(attempt, wait_s,
                           jitter=random.uniform(1 - JITTER, 1 + JITTER)))


async def _delivered(task: dict[str, Any]) -> bool:
    return await has_reply(room=task["room"], in_reply_to=voice_dispatch_id(task["task_id"]),
                           from_agent=recipient_of(task["refs"]), status="ack")


async def _newest_reply(task: dict[str, Any]) -> tuple[int, str] | None:
    """The last receipt of DOT or Duet that has not led to an offer yet."""
    return await latest_reply(room=task["room"], asked=voice_dispatches(task["task_id"], ESCALATE_TO), status="ack",
                              after_id=int(_ref_value(task["refs"], REPLY_SEEN_PREFIX) or 0))


async def _attempt(task: dict[str, Any]) -> None:
    """Одна попытка доставки под живой арендой: пост, refs, ожидание квитанции."""
    refs = task["refs"]
    if task["created_by"] == "veranda_bot" and not await verified_office_origin(task):
        await tasks.release(room=task["room"], task_id=task["task_id"], agent=AGENT,
                            fencing_token=task["fencing_token"], status="blocked",
                            note=UNVERIFIED_OFFICE_NOTE)
        log.warning("dispatcher: %s — %s", task["task_id"], UNVERIFIED_OFFICE_NOTE)
        return
    if attest_recipient_blocked(
            refs, _ref_value(refs, RECIPIENT_PREFIX),
            attested=await is_attested(task["room"], task["task_id"])):
        await tasks.release(room=task["room"], task_id=task["task_id"], agent=AGENT,
                            fencing_token=task["fencing_token"], status="blocked",
                            note=ATTEST_BLOCKED_NOTE)
        log.warning("dispatcher: %s — %s", task["task_id"], ATTEST_BLOCKED_NOTE)
        return
    fast = await _fast_public_voice(task)
    if _is_fallback(task) and not fast:
        await tasks.release(room=task["room"], task_id=task["task_id"], agent=AGENT,
                            fencing_token=task["fencing_token"], status="blocked",
                            note="резервный маршрут голосовой просьбы не подтверждён")
        return
    attempts = int(_ref_value(refs, ATTEMPTS_PREFIX) or 0) + 1
    pause = backoff_s(attempts, VOICE_RECEIPT_WAIT_S if fast and not _is_fallback(task) else RECEIPT_WAIT_S)
    try:
        message_id = await _post(task)
        refs = _with(refs, DISPATCHED_PREFIX, message_id)
        if _is_fallback(task):
            pause = FALLBACK_WAIT_S
    except Exception as e:
        log.warning("dispatcher: %s не доставлена (%s), попытка %d/%d", task["task_id"],
                    type(e).__name__, attempts, MAX_ATTEMPTS)
    refs = _with(refs, ATTEMPTS_PREFIX, str(attempts))
    refs = _with(refs, NEXT_AT_PREFIX, (utc_naive_now() + timedelta(seconds=pause)).isoformat())
    room, task_id, token = task["room"], task["task_id"], task["fencing_token"]
    await tasks.update(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                       refs=refs, extend_seconds=pause + LEASE_S)
    await task_wait.wait(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                         until_seconds=max(task_wait.MIN_WAIT_S, pause), reason=f"квитанция доставки, попытка {attempts}")
    log.info("dispatcher: %s → %s, жду квитанцию %d с (попытка %d)", task_id,
             _dispatch_recipient(task), pause, attempts)


async def _switch_to_voice_fallback(task: dict[str, Any]) -> bool:
    """No live recipient owns the card: answer from a public source or retain Vera's lease."""
    # For the narrow allowlisted rate question, an actual NBU response can be delivered
    # without relying on a sleeping Duet routine or spending a subscription.
    if rate := await nbu_public_rate():
        note, owner_result = rate
        await tasks.release(room=task["room"], task_id=task["task_id"], agent=AGENT,
                            fencing_token=task["fencing_token"], status="done",
                            note=note, owner_result=owner_result, keep_wait=False)
        return True
    refs = task["refs"]
    for prefix in (DISPATCHED_PREFIX, OFFERED_PREFIX, OFFER_ID_PREFIX, OFFER_RETRY_PREFIX):
        refs = _without(refs, prefix)
    refs = _with(refs, ATTEMPTS_PREFIX, "0")
    refs = _with(refs, NEXT_AT_PREFIX, utc_naive_now().isoformat())
    refs = [*refs, {"kind": "source", "ref": VOICE_FALLBACK_REF}]
    moved = await tasks.update(room=task["room"], task_id=task["task_id"], agent=AGENT,
                               fencing_token=task["fencing_token"], refs=refs,
                               extend_seconds=VOICE_RECEIPT_WAIT_S + LEASE_S)
    await _attempt(moved)
    return True


async def _settle_fallback(task: dict[str, Any]) -> bool:
    """DOT and Duet are both asked. The newest receipt gets the offer until somebody accepts it."""
    room, task_id, token = task["room"], task["task_id"], task["fencing_token"]
    if not _ref_value(task["refs"], DISPATCHED_PREFIX):  # the request to Duet could not be written
        return await _retry_or_block(task)
    offered = task.get("pending_handoff_to")
    reply = await _newest_reply(task)
    moves = reply is not None and reply[1] != offered
    due = parse_iso_naive(_ref_value(task["refs"], NEXT_AT_PREFIX) or "1970-01-01")
    if not moves and utc_naive_now() < due:
        return False
    if offered:
        try:
            task = await handoff.cancel(
                room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                offer_id=await handoff.active_offer_id(room, task_id, offered),
                reason="ответил другой получатель" if moves else "не принято к сроку")
        except (handoff.HandoffError, tasks.StaleLease) as e:  # accept успел раньше — не трогаем
            log.warning("dispatcher: %s — приём обогнал отмену, оставляю (%s)", task_id, e)
            return True
    if reply is not None and moves:
        return await _offer({**task, "refs": _with(task["refs"], REPLY_SEEN_PREFIX, str(reply[0]))},
                            to=reply[1], pause=max(RECEIPT_WAIT_S, int((due - utc_naive_now()).total_seconds())))
    note = OFFER_BLOCKED_NOTE if _ref_value(task["refs"], OFFERED_PREFIX) else BLOCKED_NOTE
    await tasks.release(room=room, task_id=task_id, agent=AGENT, fencing_token=task["fencing_token"],
                        status="blocked", note=note)
    log.warning("dispatcher: %s — %s", task_id, note)
    return True


async def _offer(task: dict[str, Any], *, to: str | None = None, pause: int | None = None) -> bool:
    """Квитанция есть → штатная передача получателю. Аренда `vera` живёт до приёма."""
    room, task_id, token = task["room"], task["task_id"], task["fencing_token"]
    if await is_attested(room, task_id):  # передача запрещена; берёт только dot
        await tasks.release(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                            status="open", keep_wait=False)
        log.info("dispatcher: %s доставлена (аттестована) — отпущена без передачи", task_id)
        return True
    to = to or recipient_of(task["refs"])
    if _is_fallback(task) and not await _fast_public_voice(task):
        await tasks.release(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                            status="blocked", note="резервный маршрут голосовой просьбы не подтверждён")
        return True
    if task.get("pending_handoff_to") != to:  # уже предложено (рестарт) — второй раз не шлём
        try:
            offered = await handoff.offer(room=room, task_id=task_id, agent=AGENT,
                                fencing_token=token, to_agent=to,
                                note="доставка подтверждена, берите задачу")
            offer_id = offered["offer_id"]
        except handoff.HandoffError as e:
            await tasks.release(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                                status="blocked", note=f"передача невозможна: {e}")
            log.warning("dispatcher: %s — передача невозможна (%s)", task_id, e)
            return True
    else:
        offer_id = await handoff.active_offer_id(room, task_id, to)
    pause = pause or (VOICE_RECEIPT_WAIT_S if await _fast_public_voice(task) else RECEIPT_WAIT_S)
    refs = _with(_without(task["refs"], OFFER_RETRY_PREFIX), OFFERED_PREFIX, to)
    if offer_id:
        refs = _with(refs, OFFER_ID_PREFIX, offer_id)
    refs = _with(refs, NEXT_AT_PREFIX, (utc_naive_now() + timedelta(seconds=pause)).isoformat())
    await tasks.update(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                       refs=refs, extend_seconds=pause + LEASE_S)
    await task_wait.wait(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                         until_seconds=max(task_wait.MIN_WAIT_S, pause), reason=f"приём передачи агентом {to}")
    log.info("dispatcher: %s предложена %s, жду handoff_accept %d с", task_id, to, pause)
    return True


async def _offer_lapsed(task: dict[str, Any]) -> bool:
    """Предложение отклонено или не принято к сроку: снять и повторить с паузой или блок."""
    room, task_id, token = task["room"], task["task_id"], task["fencing_token"]
    try:
        if task.get("pending_handoff_to"):
            task = await handoff.cancel(room=room, task_id=task_id, agent=AGENT,
                                        fencing_token=token, reason="не принято к сроку",
                                        offer_id=_ref_value(task["refs"], OFFER_ID_PREFIX))
    except (handoff.HandoffError, tasks.StaleLease) as e:  # accept успел раньше — не трогаем
        log.warning("dispatcher: %s — приём обогнал отмену, оставляю (%s)", task_id, e)
        return True
    token = task["fencing_token"]
    if await _fast_public_voice(task):
        return await _switch_to_voice_fallback(task)
    attempts = int(_ref_value(task["refs"], ATTEMPTS_PREFIX) or 0)
    if attempts >= MAX_ATTEMPTS:
        await tasks.release(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                            status="blocked", note=OFFER_BLOCKED_NOTE)
        log.warning("dispatcher: %s — %s", task_id, OFFER_BLOCKED_NOTE)
        return True
    attempts += 1
    pause = backoff_s(attempts)
    refs = _with(_without(task["refs"], OFFERED_PREFIX), OFFER_RETRY_PREFIX, "1")
    refs = _without(refs, OFFER_ID_PREFIX)
    refs = _with(refs, ATTEMPTS_PREFIX, str(attempts))
    refs = _with(refs, NEXT_AT_PREFIX, (utc_naive_now() + timedelta(seconds=pause)).isoformat())
    await tasks.update(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                       refs=refs, extend_seconds=pause + LEASE_S)
    await task_wait.wait(room=room, task_id=task_id, agent=AGENT, fencing_token=token,
                         until_seconds=pause, reason=f"повтор передачи, попытка {attempts}")
    return True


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


async def _retry_or_block(task: dict[str, Any]) -> bool:
    if utc_naive_now() < parse_iso_naive(_ref_value(task["refs"], NEXT_AT_PREFIX) or "1970-01-01"):
        return False
    if int(_ref_value(task["refs"], ATTEMPTS_PREFIX) or 0) >= MAX_ATTEMPTS:
        await tasks.release(room=task["room"], task_id=task["task_id"], agent=AGENT,
                            fencing_token=task["fencing_token"], status="blocked", note=BLOCKED_NOTE)
        log.warning("dispatcher: %s — %s", task["task_id"], BLOCKED_NOTE)
        return True
    await _attempt(task)
    return True


async def _pending() -> list[dict[str, Any]]:
    return [t for t in await task_queue.held_by(room=help_room(), agent=AGENT)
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
                    return False
                # The pass works in other sessions, and losing this one would release the key early.
                await allow_longer(db, idle_s=PASS_IDLE_S)
            return await _dispatch_one()


async def _dispatch_one() -> bool:
    if await _settle_pending():
        return True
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
        return False
    try:
        await _attempt(task)
    except tasks.StaleLease:
        log.warning("dispatcher: аренда %s потеряна — пропускаю", task["task_id"])
    return True


async def run_forever(owner_id: int) -> None:
    if owner_id == 0:
        log.error("dispatcher: OWNER_TELEGRAM_ID is missing; dispatch disabled")
        return
    while True:
        try:
            await dispatch_one()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("dispatcher: pass failed")
        await asyncio.sleep(2.0)
