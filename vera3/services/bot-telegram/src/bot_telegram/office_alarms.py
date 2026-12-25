"""Security alarms to the owner, at once and at night."""
from __future__ import annotations

import asyncio
import logging
import re

from aiogram.types import Message
from vera_shared.inbox import owner_actions
from vera_shared.inbox.alarm import Alarm, Edit, alarm_event, mail_alarm
from vera_shared.timeutil import utc_naive_now

from bot_telegram.message_style import card
from bot_telegram.message_style import link as styled_link

log = logging.getLogger(__name__)
PASS_S = 5
MORE = "Ещё одно срочное в этом чате"
ASK = "Если это были вы, ответьте на это сообщение «это я», и я запомню устройство."
_MINE = re.compile(
    r"(?:да,? )?(?:это )?(?:был )?(?:я|мой вход|мое устройство|мой (?:ноутбук|ноут|телефон|смартфон|компьютер)"
    r"|я (?:вошел|входил|зашел|заходил|авторизовался))(?: с (?:ноутбука|ноута|телефона|смартфона|компьютера))?[.!]*")


def _link(event_id: int) -> str:
    return f"https://my.zapleo.com/#event:{event_id}"


def _message(alarm: Alarm) -> tuple[str, str]:
    link = _link(alarm.event_id)
    title = "Срочное сообщение" if alarm.urgent else "Тревога безопасности"
    tail = "\n\nDOT и Claude Duet получили карточку." if alarm.task_id else ""
    if alarm.login:
        tail = f"\n\n{ASK}{tail}"
    blocks = [alarm.title, *([alarm.description] if alarm.description else [])]
    plain = "\n".join(blocks)
    more = "".join(f"\n{styled_link(MORE, _link(each))}" for each in alarm.more)
    plain_more = "".join(f"\n{MORE} {_link(each)}" for each in alarm.more)
    return (f"{card(title, blocks=blocks)}\n\n{styled_link('Сообщение в Пульте', link)}{more}{tail}",
            f"{title}\n\n{plain}\n\nСообщение в Пульте {link}{plain_more}{tail}")


async def post_alarm(edit: Edit | None = None) -> bool:
    return await mail_alarm(utc_naive_now(), _message, edit)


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


async def alarm_loop(edit: Edit) -> None:
    while True:
        try:
            await post_alarm(edit)
        except Exception as exc:
            log.warning("Office alarm pass failed: %s", type(exc).__name__)
        await asyncio.sleep(PASS_S)
