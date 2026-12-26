"""Отправка задачи получателю: текст, пост в комнату, квитанции и одна попытка доставки."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.office.owner_routing import verified_office_origin
from vera_shared.redact import redact_secrets
from vera_shared.room import task_wait, tasks
from vera_shared.room.messages import has_reply, latest_reply, post_message
from vera_shared.timeutil import parse_iso_naive, utc_naive_now
from vera_shared.voice_help.attest_state import is_attested
from vera_shared.voice_help.policy import (
    AGENT,
    DEFAULT_PROJECT,
    ESCALATE_TO,
    VOICE_RECEIPT_WAIT_S,
    attest_recipient_blocked,
    can_fallback_public_voice,
    voice_dispatch_id,
    voice_dispatches,
)

from bot_telegram.dispatch_state import (
    ATTEMPTS_PREFIX,
    ATTEST_BLOCKED_NOTE,
    BLOCKED_NOTE,
    DISPATCHED_PREFIX,
    FALLBACK_WAIT_S,
    LEASE_S,
    LOGGER_NAME,
    MAX_ATTEMPTS,
    NEXT_AT_PREFIX,
    RECEIPT_WAIT_S,
    RECIPIENT_PREFIX,
    REPLY_SEEN_PREFIX,
    TITLE_CHARS,
    UNVERIFIED_OFFICE_NOTE,
    _dispatch_recipient,
    _is_fallback,
    _ref_value,
    _with,
    backoff_s,
    recipient_of,
)

log = logging.getLogger(LOGGER_NAME)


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


async def _post(task: dict[str, Any]) -> str:
    message_id = voice_dispatch_id(task["task_id"], fallback=_is_fallback(task))
    await post_message(room=task["room"], message_id=message_id, from_agent=AGENT,
                       to_agent=_dispatch_recipient(task), task_id=task["task_id"],
                       status="request", body=(fallback_body if _is_fallback(task) else dispatch_body)(task))
    return message_id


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
