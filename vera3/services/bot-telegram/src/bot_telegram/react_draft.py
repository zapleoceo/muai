"""Action "draft" of a reaction rule: a reply draft in the input field of the same chat.

The reaction loop calls `handle` for each matched message. The incoming text reaches a
model only when the owner set allow_llm on that rule; otherwise he gets a plain notice.
The userbot only saves a Telegram draft in the chat the message came from, as a reply to
it; the owner sends it himself. Nothing is sent to anyone but the owner, nothing is
stored with text, nothing is marked read.
"""
from __future__ import annotations

import logging
import os
from datetime import timedelta
from html import escape

import httpx
from aiogram import Bot
from vera_shared.db import react_context, react_log, react_rules
from vera_shared.db.react_rules import Rule
from vera_shared.llm.client import LLMCallFailed
from vera_shared.telegram_react import settings
from vera_shared.telegram_react.match import Incoming, match
from vera_shared.timeutil import utc_naive_now

from bot_telegram.react_prompt import compose

log = logging.getLogger(__name__)
EXCERPT_CHARS = 200
HISTORY = 10
# Outcomes where the model was actually asked: only these count toward draft_per_hour.
MODEL_OUTCOMES = ("draft_saved", "owner_draft_kept", "draft_failed", "notified_llm_failed",
                  "notified_empty")
USERBOT = "http://ingestor-telegram:8000"


def _excerpt(text: str) -> str:
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS] + "…"


def notice_html(incoming: Incoming, rule: Rule, headline: str, draft: str | None = None) -> str:
    chat = escape(incoming.chat_title or str(incoming.chat_id))
    tail = f"\nЧерновик:\n<pre>{escape(draft)}</pre>" if draft else ""
    return (f"<b>{escape(headline)}</b>\nПравило: «{escape(rule.name)}»\n"
            f"От: {escape(incoming.sender_name or '—')}\nЧат: {chat}\n"
            f"<pre>{escape(_excerpt(incoming.text))}</pre>{tail}")


async def save_in_chat(rule_id: int, incoming: Incoming, reply_to: int | None, text: str) -> str:
    """The userbot's answer: draft_saved, owner_draft_kept, or a refusal reason."""
    secret = os.environ.get("DUET_APPROVAL_SECRET", "")
    try:
        async with httpx.AsyncClient(base_url=USERBOT, timeout=40, trust_env=False) as client:
            response = await client.post(
                "/duet/react_draft", headers={"X-Duet-Approval": secret},
                json={"rule_id": rule_id, "event_id": incoming.event_id,
                      "chat_id": incoming.chat_id, "reply_to": reply_to, "text": text})
    except httpx.HTTPError as exc:
        log.warning("react draft: userbot unreachable: %s", type(exc).__name__)
        return "userbot_unreachable"
    body = response.json() if response.headers.get("content-type", "").startswith(
        "application/json") else {}
    return str(body.get("status") or body.get("detail") or f"http_{response.status_code}")


async def _say(bot: Bot, owner_id: int, html: str, outcome: str) -> str:
    await bot.send_message(owner_id, html)
    return outcome


async def current(rule: Rule, incoming: Incoming) -> Rule | None:
    """An edit can exclude this chat or give another rule priority over this draft."""
    fresh = match(await react_rules.enabled_rules(), incoming)
    if fresh is None or fresh.id != rule.id or fresh.action != "draft":
        return None
    return fresh


async def handle(bot: Bot, owner_id: int, incoming: Incoming, rule: Rule) -> str:
    """Outcome for react_log; only the owner gets a message from here."""
    if owner_id == 0:
        raise RuntimeError("OWNER_TELEGRAM_ID not set — refusing to send")
    since = utc_naive_now() - timedelta(hours=1)
    if await react_log.count_since("draft", since, MODEL_OUTCOMES) >= settings.draft_per_hour():
        return "rate_limited"
    rule = await current(rule, incoming)
    if rule is None:
        return "rule_inactive"
    if not rule.allow_llm:
        return await _say(bot, owner_id, notice_html(
            incoming, rule, "Новое сообщение; черновик без модели выключен (нет allow_llm)"),
            "notified_no_llm")
    if not os.environ.get("DUET_APPROVAL_SECRET", ""):
        return await _say(bot, owner_id, notice_html(
            incoming, rule, "Новое сообщение; черновик не записать: нет DUET_APPROVAL_SECRET"),
            "notified_no_secret")
    lines = await react_context.chat_lines(incoming.chat_id, incoming.event_id, HISTORY)
    # Re-read right before the model sees the chat: allow_llm may have been switched off.
    rule = await current(rule, incoming)
    if rule is None or not rule.allow_llm:
        return "rule_inactive"
    try:
        text = await compose(rule, incoming.chat_title, lines)
    except LLMCallFailed as exc:
        log.warning("react draft: model unavailable for event %s: %s",
                    incoming.event_id, type(exc).__name__)
        return await _say(bot, owner_id, notice_html(
            incoming, rule, "Новое сообщение; черновик не получился: модель недоступна"),
            "notified_llm_failed")
    if not text:
        return await _say(bot, owner_id, notice_html(
            incoming, rule, "Новое сообщение; модель вернула пустой черновик"), "notified_empty")
    reply_to = await react_context.source_message_id(incoming.event_id)
    rule = await current(rule, incoming)
    if rule is None or not rule.allow_llm:
        return "rule_inactive"
    status = await save_in_chat(rule.id, incoming, reply_to, text)
    chat = incoming.chat_title or str(incoming.chat_id)
    if status == "draft_saved":
        return await _say(bot, owner_id, notice_html(
            incoming, rule, f"Черновик в чате {chat} готов"), "draft_saved")
    if status == "owner_draft_kept":
        return await _say(bot, owner_id, notice_html(
            incoming, rule, f"В чате {chat} уже есть твой черновик, не трогаю. Вариант Веры:",
            text), "owner_draft_kept")
    if status == "rule_inactive":
        return "rule_inactive"
    return await _say(bot, owner_id, notice_html(
        incoming, rule, f"Черновик в чат {chat} не записан ({status}). Вариант Веры:", text),
        "draft_failed")
