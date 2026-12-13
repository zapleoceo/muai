"""Owner's buttons on a reply draft: Send / Edit / Skip, and his reply that edits the draft.

Only a press whose from.id is OWNER_TELEGRAM_ID, on the very message that shows the
draft, counts, and only once. Send hands the draft id to the userbot over the secret
that only bot-telegram and ingestor-telegram hold.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from html import escape

import httpx
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from vera_shared.db import duet_pending
from vera_shared.db import react_drafts as drafts

log = logging.getLogger(__name__)
PREFIX = "tr:"
USERBOT = "http://ingestor-telegram:8000"
EDIT_CHARS = 3500
UNKNOWN = "Результат неизвестен: проверь чат, прежде чем отправлять снова."
Execute = Callable[[str], Awaitable[str]]
_KINDS = {"s": "send", "e": "edit", "k": "skip"}


def buttons(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Отправить", callback_data=f"{PREFIX}s:{draft_id}"),
        InlineKeyboardButton(text="Изменить", callback_data=f"{PREFIX}e:{draft_id}"),
        InlineKeyboardButton(text="Пропустить", callback_data=f"{PREFIX}k:{draft_id}")]])


def edited_html(item: drafts.Draft) -> str:
    return (f"<b>Черновик изменён</b>\nЧат: {escape(item.chat_title or str(item.chat_id))}\n"
            f"<pre>{escape(item.text or '')}</pre>\n"
            "Без нажатия «Отправить» никому ничего не уйдёт.")


async def close(bot: Bot, owner_id: int, message_id: int | None, note: str) -> None:
    if not message_id:
        return
    try:
        await bot.edit_message_reply_markup(chat_id=owner_id, message_id=message_id,
                                            reply_markup=None)
        await bot.send_message(owner_id, note, reply_to_message_id=message_id)
    except TelegramBadRequest:
        log.info("react draft: message %s already gone", message_id)


async def call_userbot(draft_id: str) -> str:
    secret = os.environ.get("DUET_APPROVAL_SECRET", "")
    if not secret:
        return "Не отправлено: в боте не настроен DUET_APPROVAL_SECRET."
    try:
        async with httpx.AsyncClient(base_url=USERBOT, timeout=40, trust_env=False) as client:
            response = await client.post("/duet/react_execute", json={"draft_id": draft_id},
                                         headers={"X-Duet-Approval": secret})
    except httpx.HTTPError:
        log.warning("react draft: userbot unreachable for %s", draft_id)
        return UNKNOWN
    if response.status_code == 200:
        return "Отправлено."
    if response.status_code == 502:
        return UNKNOWN
    return f"Не отправлено (HTTP {response.status_code})."


async def press(bot: Bot, owner_id: int, data: str, from_id: int | None,
                message_id: int | None, execute: Execute = call_userbot) -> str:
    """Toast for the pressed button; anything but the owner on the draft changes nothing."""
    if owner_id == 0 or from_id != owner_id or message_id is None:
        return ""
    code, _, draft_id = data.removeprefix(PREFIX).partition(":")
    if code not in _KINDS or not draft_id:
        return ""
    outcome = await drafts.decide(draft_id, message_id, _KINDS[code])
    if outcome == "stale":
        return "Уже решено или время вышло."
    if outcome == drafts.EDITING:
        await close(bot, owner_id, message_id, "Пришли новый текст ответом на следующее сообщение.")
        prompt = await bot.send_message(owner_id, "Новый текст черновика:",
                                        reply_markup=ForceReply(selective=True))
        await drafts.awaiting_edit(draft_id, prompt.message_id)
        return "Жду новый текст."
    if outcome == "revoked":
        note = "Не отправлено: правило удалено или выключено."
    elif outcome == "skipped":
        note = "Пропущено, ничего не отправлено."
    else:
        note = await execute(draft_id)
    await close(bot, owner_id, message_id, note)
    return note


async def take_reply(bot: Bot, owner_id: int, from_id: int | None, reply_to: int | None,
                     text: str) -> bool:
    """True if this owner message was the new text for a draft being edited."""
    if owner_id == 0 or from_id != owner_id or reply_to is None:
        return False
    text = text.strip()
    if not text or len(text) > EDIT_CHARS:
        if not await drafts.is_editing(reply_to):
            return False
        await bot.send_message(owner_id, f"Нужен непустой текст до {EDIT_CHARS} символов: "
                                         "пришли его ответом на то же сообщение.")
        return True
    try:
        item = await drafts.replace_text(reply_to, text)
    except duet_pending.SecretMissing:
        log.warning("react draft: edit refused, DUET_APPROVAL_SECRET missing")
        return False
    if item is None:
        return False
    sent = await bot.send_message(owner_id, edited_html(item), reply_markup=buttons(item.id))
    await drafts.shown(item.id, sent.message_id)
    return True


def callbacks(owner_id: int) -> Router:
    router = Router(name="telegram-react-draft")

    @router.callback_query(F.data.startswith(PREFIX))
    async def on_react_draft(callback: CallbackQuery) -> None:
        message_id = callback.message.message_id if isinstance(callback.message, Message) else None
        toast = await press(callback.bot, owner_id, callback.data or "",
                            callback.from_user.id if callback.from_user else None, message_id)
        await callback.answer(toast)

    return router
