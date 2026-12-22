"""Send security alarms to the owner at once, through the same single path as other Office notices."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from html import escape

from vera_shared.inbox.alarm import Alarm, claim_alarm, settle_alarm
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.delivery_claim import classify_send_error

log = logging.getLogger(__name__)
PASS_S = 5
Send = Callable[[str, str], Awaitable[int]]


def _message(alarm: Alarm) -> tuple[str, str]:
    link = f"https://my.zapleo.com/#event:{alarm.event_id}"
    head = f"Тревога безопасности\n{alarm.title}"
    tail = "\n\nDOT и Claude Duet получили карточку." if alarm.task_id else ""
    return (f'{escape(head, quote=False)}\n\n<a href="{escape(link)}">Сообщение в Пульте</a>{tail}',
            f"{head}\n\nСообщение в Пульте {link}{tail}")


async def send_alarm(send: Send) -> bool:
    alarm = await claim_alarm(utc_naive_now())
    if alarm is None:
        return False
    try:
        receipt = await send(*_message(alarm))
    except Exception as exc:
        log.warning("Office alarm failed: %s", type(exc).__name__)
        state = "rejected" if classify_send_error(exc) == "error" else "unknown"
        await settle_alarm(alarm.event_id, state, utc_naive_now(), retry_after=getattr(exc, "retry_after", 0))
    else:
        sent = type(receipt) is int and receipt > 0
        await settle_alarm(alarm.event_id, "sent" if sent else "unknown", utc_naive_now(),
                           receipt=receipt if sent else None)
    return True


async def alarm_loop(send: Send) -> None:
    while True:
        try:
            await send_alarm(send)
        except Exception as exc:
            log.warning("Office alarm pass failed: %s", type(exc).__name__)
        await asyncio.sleep(PASS_S)
