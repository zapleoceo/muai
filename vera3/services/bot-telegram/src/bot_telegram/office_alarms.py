"""Security alarms to the owner, at once and at night."""
from __future__ import annotations

import asyncio
import logging
import re

from aiogram.types import Message
from vera_shared.inbox import owner_actions
from vera_shared.inbox.alarm import Alarm, alarm_event, mail_alarm
from vera_shared.room.office_report import task_link
from vera_shared.timeutil import utc_naive_now

from bot_telegram.message_style import card
from bot_telegram.message_style import link as styled_link

log = logging.getLogger(__name__)
PASS_S = 5
ASK = "Если это были вы, ответьте на это сообщение «это я», и я запомню устройство."
_MINE = re.compile(
    r"(?:да,? )?(?:это )?(?:был )?(?:я|мой вход|мое устройство|мой (?:ноутбук|ноут|телефон|смартфон|компьютер)"
    r"|я (?:вошел|входил|зашел|заходил|авторизовался))(?: с (?:ноутбука|ноута|телефона|смартфона|компьютера))?[.!]*")


URGENT_ACTION = "Что сделать: проверьте исходное сообщение в Пульте."
SECURITY_ACTION = "Что сделать: проверьте, ожидаемо ли это событие; если нет, проверьте доступ в соответствующем сервисе."


def _message(alarm: Alarm) -> tuple[str, str]:
    link = f"https://my.zapleo.com/#event:{alarm.event_id}"
    title = "Срочное сообщение" if alarm.urgent else "Тревога безопасности"
    # Old queued alarms may not contain a description with an action.
    action = URGENT_ACTION if alarm.urgent else SECURITY_ACTION
    blocks = [alarm.description] if alarm.description else []
    if not alarm.urgent or "Что сделать:" not in alarm.description:
        blocks.append(action)
    if alarm.login:
        blocks.append(ASK)
    source = "Источник" if alarm.urgent or not alarm.known else "Что произошло"
    fields = [(name, value) for name, value in (("От кого", alarm.sender), ("Тема", alarm.subject), ("Суть", alarm.gist),
                                                (source, alarm.title)) if value]
    html = card(title, fields, blocks)
    plain = "\n".join([title, *(f"{name} — {value}" for name, value in fields)]) + "\n\n" + "\n\n".join(blocks)
    tail_html, tail_plain = "", ""
    if alarm.task_id:
        task = task_link(alarm.task_id)
        tail_html = "\n" + styled_link("Карточка Офиса", task)
        tail_plain = "\nКарточка Офиса " + task
    return (f"{html}\n\n{styled_link('Сообщение в Пульте', link)}{tail_html}",
            f"{plain}\n\nСообщение в Пульте {link}{tail_plain}")


async def post_alarm() -> bool:
    return await mail_alarm(utc_naive_now(), _message)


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


async def alarm_loop() -> None:
    while True:
        try:
            await post_alarm()
        except Exception as exc:
            log.warning("Office alarm pass failed: %s", type(exc).__name__)
        await asyncio.sleep(PASS_S)
