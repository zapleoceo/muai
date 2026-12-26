"""Передача доставленной задачи получателю и резервный маршрут голосовой просьбы."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from vera_shared.room import handoff, task_wait, tasks
from vera_shared.timeutil import parse_iso_naive, utc_naive_now
from vera_shared.voice_help.attest_state import is_attested
from vera_shared.voice_help.nbu_rate import nbu_public_rate
from vera_shared.voice_help.policy import (
    AGENT,
    VOICE_FALLBACK_REF,
    VOICE_RECEIPT_WAIT_S,
)

from bot_telegram.dispatch_delivery import (
    _attempt,
    _fast_public_voice,
    _newest_reply,
    _retry_or_block,
)
from bot_telegram.dispatch_state import (
    ATTEMPTS_PREFIX,
    BLOCKED_NOTE,
    DISPATCHED_PREFIX,
    LEASE_S,
    LOGGER_NAME,
    MAX_ATTEMPTS,
    NEXT_AT_PREFIX,
    OFFER_BLOCKED_NOTE,
    OFFER_ID_PREFIX,
    OFFER_RETRY_PREFIX,
    OFFERED_PREFIX,
    RECEIPT_WAIT_S,
    REPLY_SEEN_PREFIX,
    _is_fallback,
    _ref_value,
    _with,
    _without,
    backoff_s,
    recipient_of,
)

log = logging.getLogger(LOGGER_NAME)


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
