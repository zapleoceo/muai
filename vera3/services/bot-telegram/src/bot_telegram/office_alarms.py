"""Send security alarms to the owner at once, through the same single path as other Office notices."""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable

from aiogram.types import Message
from vera_shared.inbox import owner_actions
from vera_shared.inbox.alarm import Alarm, alarm_event, claim_alarm, settle_alarm
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.delivery_claim import classify_send_error

from bot_telegram.message_style import card
from bot_telegram.message_style import link as styled_link

log = logging.getLogger(__name__)
PASS_S = 5
Send = Callable[[str, str], Awaitable[int]]
ASK = "Если это были вы, ответьте на это сообщение «это я», и я запомню устройство."
_MINE = re.compile(
    r"(?:да,? )?(?:это )?(?:был )?(?:я|мой вход|мое устройство|мой (?:ноутбук|ноут|телефон|смартфон|компьютер)"
    r"|я (?:вошел|входил|зашел|заходил|авторизовался))(?: с (?:ноутбука|ноута|телефона|смартфона|компьютера))?[.!]*")


def _message(alarm: Alarm) -> tuple[str, str]:
    link = f"https://my.zapleo.com/#event:{alarm.event_id}"
    title = "Срочное сообщение" if alarm.urgent else "Тревога безопасности"
    tail = "\n\nDOT и Claude Duet получили карточку." if alarm.task_id else ""
    if alarm.login:
        tail = f"\n\n{ASK}{tail}"
    blocks = [alarm.title, *([alarm.description] if alarm.description else [])]
    plain = "\n".join(blocks)
    return (f"{card(title, blocks=blocks)}\n\n{styled_link('Сообщение в Пульте', link)}{tail}",
            f"{title}\n\n{plain}\n\nСообщение в Пульте {link}{tail}")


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


async def handle_reply(message: Message, owner: int, bot: int) -> bool:
    """Only the owner's own plain "it was me" to our alarm teaches the dispatcher. Other text is ordinary chat."""
    original = message.reply_to_message
    if (not owner or not message.from_user or message.from_user.id != owner or message.chat.id != owner
            or not original or not original.from_user or original.from_user.id != bot
            or not _MINE.fullmatch(" ".join((message.text or "").casefold().replace("ё", "е").split()))):
        return False
    event = await alarm_event(original.message_id)
    if event is None:
        return False
    try:
        made = await owner_actions.mark_expected(str(event), recorded_by="telegram")
    except (LookupError, owner_actions.NotSecurityAlert, ValueError):
        text = "Запомнить не получилось: тревога уже закрыта или в ней нет данных об устройстве."
    else:
        known = (made.system in owner_actions.LOGIN_SYSTEMS and made.confirmed
                 and made.recorded_by in owner_actions.BY_OWNER)
        text = ("Запомнил. Такой же вход с этого устройства и места больше не вызовет тревогу." if known
                else "Записал, что это были вы.")
    await message.reply(text, parse_mode=None)
    return True


async def alarm_loop(send: Send) -> None:
    while True:
        try:
            await send_alarm(send)
        except Exception as exc:
            log.warning("Office alarm pass failed: %s", type(exc).__name__)
        await asyncio.sleep(PASS_S)
