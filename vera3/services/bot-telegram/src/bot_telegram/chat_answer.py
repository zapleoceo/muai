"""Private questions use a single Telegram message for both passes."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import LinkPreviewOptions, Message
from vera_shared import outgoing_editor
from vera_shared.office import chat_answer
from vera_shared.room.office_report import result_parts
from vera_shared.voice_help.preliminary import TEXT_CHARS, internal_marker
from vera_shared.voice_help.quick_route import quick_declined

from bot_telegram.brain import ask_brain, save_event
from bot_telegram.office_links import result_body

log = logging.getLogger(__name__)
WAITING = "⚡ Проверяю данные…"


async def begin(message: Message, query: str) -> None:
    owner = message.chat.id
    reply = await message.reply(WAITING)
    event_id = await save_event(owner, message.message_id, "user", query, sender_id=owner,
                                occurred_at=message.date, private=True, verify_reply_id=reply.message_id,
                                reply_to_msg_id=message.reply_to_message.message_id if message.reply_to_message else None)
    if event_id == 0:
        # A replay has its own fresh placeholder. Preserve the one attached to the first delivery.
        await reply.delete()
        return
    if event_id is None:
        await reply.edit_text("Не удалось зарегистрировать вопрос для проверки. Попробуйте ещё раз.")
        return

    async def edit(text: str) -> None:
        async with asyncio.timeout(5):
            await reply.edit_text("⚡ " + result_body(text)[0], link_preview_options=LinkPreviewOptions(is_disabled=True))

    try:
        answer = await ask_brain(query, owner, owner, preview=True)
        text = answer.raw.strip()
        if (answer.provider in ("—", "external-source-required") or quick_declined(text)
                or internal_marker(text) or len(text) > TEXT_CHARS
                or text.startswith(("LLM не ответил", "Не могу обратиться к LLM"))):
            return
        text = outgoing_editor.prepare(text, channel="telegram_bot", audience="owner", purpose="reply", markup="markdown")
        if len(text) > TEXT_CHARS or any("://" in words for words, _ in result_parts(text)):
            return
        await chat_answer.preview(event_id, reply.message_id, text, edit)
    except Exception as exc:
        # The Office already owns the final answer. A late search can't replace it with an error.
        log.warning("Telegram preview unavailable: %s", type(exc).__name__)


async def verified(bot: Bot, owner: int, mid: int, original: int, html: str, plain: str) -> int:
    try:
        await bot.edit_message_text(html, chat_id=owner, message_id=mid,
                                    link_preview_options=LinkPreviewOptions(is_disabled=True))
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            raise
    # Only the checked version belongs in conversation history.
    await save_event(owner, mid, "vera", plain.removeprefix("✅ "), private=True, reply_to_msg_id=original)
    return mid
