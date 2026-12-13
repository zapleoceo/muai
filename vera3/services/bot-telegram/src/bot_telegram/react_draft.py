"""Action "draft" of a reaction rule: a reply draft for the owner, sent only by his button.

The reaction loop calls `handle` for each matched message. The incoming text reaches a
model only when the owner set allow_llm on that rule; otherwise he gets a plain notice.
The draft always targets the chat the message came from; nothing here sends to anyone
but the owner.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from html import escape

from aiogram import Bot
from vera_shared.db import duet_direct, react_context, react_log
from vera_shared.db import react_drafts as drafts
from vera_shared.db.react_rules import Rule
from vera_shared.llm.client import LLMCallFailed
from vera_shared.telegram_react import settings
from vera_shared.telegram_react.match import Incoming
from vera_shared.timeutil import utc_naive_now

from bot_telegram import react_press
from bot_telegram.react_prompt import compose

log = logging.getLogger(__name__)
EXCERPT_CHARS = 200
HISTORY = 10


def _excerpt(text: str) -> str:
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS] + "…"


def _who(incoming: Incoming) -> str:
    chat = escape(incoming.chat_title or str(incoming.chat_id))
    return f"От: {escape(incoming.sender_name or '—')}\nЧат: {chat}"


def notice_html(incoming: Incoming, rule: Rule, reason: str) -> str:
    return (f"<b>Новое сообщение по правилу «{escape(rule.name)}»</b>\n{_who(incoming)}\n"
            f"<pre>{escape(_excerpt(incoming.text))}</pre>\n{reason}")


def draft_html(incoming: Incoming, rule: Rule, draft: str) -> str:
    return (f"<b>Черновик ответа по правилу «{escape(rule.name)}»</b>\n{_who(incoming)}\n"
            f"Сообщение:\n<pre>{escape(_excerpt(incoming.text))}</pre>\n"
            f"Черновик:\n<pre>{escape(draft)}</pre>\n"
            "Без нажатия «Отправить» никому ничего не уйдёт.")


async def sweep(bot: Bot, owner_id: int) -> None:
    for item in await drafts.expire_overdue():
        await react_press.close(bot, owner_id, item.notice_message_id,
                                "Черновик не отправлен: время вышло.")


async def _notice(bot: Bot, owner_id: int, incoming: Incoming, rule: Rule, reason: str,
                  outcome: str) -> str:
    await bot.send_message(owner_id, notice_html(incoming, rule, reason))
    return outcome


async def handle(bot: Bot, owner_id: int, incoming: Incoming, rule: Rule) -> str:
    """Outcome for react_log; the owner is the only recipient of anything sent here."""
    if owner_id == 0:
        raise RuntimeError("OWNER_TELEGRAM_ID not set — refusing to send")
    await sweep(bot, owner_id)
    since = utc_naive_now() - timedelta(hours=1)
    if await react_log.count_since("draft", since) >= settings.draft_per_hour():
        return "rate_limited"
    if not rule.allow_llm:
        return await _notice(bot, owner_id, incoming, rule,
                             "Черновик без модели выключен: у правила нет allow_llm.",
                             "notified_no_llm")
    if not duet_direct.configured():
        return await _notice(bot, owner_id, incoming, rule,
                             "Черновик негде хранить: не настроен DUET_APPROVAL_SECRET.",
                             "notified_no_secret")
    lines = await react_context.chat_lines(incoming.chat_id, incoming.event_id, HISTORY)
    try:
        text = await compose(rule, incoming.chat_title, lines)
    except LLMCallFailed as exc:
        log.warning("react draft: model unavailable for event %s: %s",
                    incoming.event_id, type(exc).__name__)
        return await _notice(bot, owner_id, incoming, rule,
                             "Черновик не получился: модель недоступна.", "notified_llm_failed")
    if not text:
        return await _notice(bot, owner_id, incoming, rule,
                             "Черновик не получился: модель вернула пустой ответ.",
                             "notified_empty")
    reply_to = await react_context.source_message_id(incoming.event_id)
    item = await drafts.create(rule.id, incoming.chat_id, incoming.chat_title, reply_to, text)
    sent = await bot.send_message(owner_id, draft_html(incoming, rule, text),
                                  reply_markup=react_press.buttons(item.id))
    await drafts.shown(item.id, sent.message_id)
    return "drafted"
