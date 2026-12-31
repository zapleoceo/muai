"""Private Telegram transport for the Studio review. The run itself is the delivery journal."""
from __future__ import annotations

import asyncio
import logging
import re

from aiogram import Bot
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from vera_shared import outgoing_editor
from vera_shared.office import architecture_review as review

from bot_telegram.architecture_card import render

PREFIX = "ar:"
log = logging.getLogger(__name__)


async def press(owner: int, sender: int, chat: int, message: int, data: str) -> str:
    match = re.fullmatch(r"ar:([aqr]):([0-9a-f-]{36}):([0-5]):([0-9a-f]{16})", data)
    if not owner or sender != owner or chat != owner or not match:
        return review.CLOSED
    action, key, index, version = match.groups()
    return await review.decide(key, int(index), version, message, action)


async def deliver(bot: Bot, owner: int, key: str) -> None:
    if not owner or not (reserved := await review.take(key)):
        return
    index, finding = reserved
    version = finding.version()
    try:
        buttons = [InlineKeyboardButton(text=label, callback_data=f"{PREFIX}{code}:{key}:{index}:{version[:16]}")
                   for code, label in (("a", "Одобрить"), ("q", "Уточнить"), ("r", "Отклонить"))]
        photo = BufferedInputFile(await asyncio.to_thread(render, finding), filename="proposal.png")
        caption = outgoing_editor.prepare(finding.caption(), channel="telegram_bot", audience="owner",
                                          purpose="approval", locked=True)
        sent = await bot.send_photo(owner, photo, caption=caption, parse_mode=None, protect_content=True,
                                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]))
    except Exception as exc:
        log.warning("Studio review %s: delivery uncertain (%s)", key, type(exc).__name__)
        await review.delivered(key, index, version, None)
        return
    await review.delivered(key, index, version, sent.message_id)


async def run_forever(bot: Bot, owner: int) -> None:
    while True:
        try:
            for key in await review.waiting():
                await deliver(bot, owner, key)
        except Exception as exc:
            log.warning("Studio review unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(15)
