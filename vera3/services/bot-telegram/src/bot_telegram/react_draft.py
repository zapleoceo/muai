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

import httpx
from vera_shared.db import react_context, react_log, react_rules
from vera_shared.db.react_rules import Rule
from vera_shared.llm.client import LLMCallFailed
from vera_shared.owner_mail.box import Letter
from vera_shared.owner_mail.policy import Topic
from vera_shared.telegram_react import settings
from vera_shared.telegram_react.match import Incoming, match
from vera_shared.timeutil import utc_naive_now

from bot_telegram.message_style import Quote, card
from bot_telegram.react_notify import event_link, excerpt, incoming_fields
from bot_telegram.react_prompt import compose

log = logging.getLogger(__name__)
HISTORY = 10
# Outcomes where the model was actually asked: only these count toward draft_per_hour.
MODEL_OUTCOMES = ("draft_saved", "owner_draft_kept", "draft_failed", "notified_llm_failed",
                  "notified_empty")
USERBOT = "http://ingestor-telegram:8000"


REPLY_YOURSELF = "Что сделать: черновика нет, ответьте в чате сами."


def notice_html(incoming: Incoming, rule: Rule, headline: str, draft: str | None = None,
                action: str = REPLY_YOURSELF) -> str:
    quotes = [Quote(excerpt(incoming.text))]
    if draft:
        quotes.append(Quote(draft, "Черновик"))
    return card(headline, [("Правило", rule.name), *incoming_fields(incoming)], quotes,
                note=action) + event_link(incoming.event_id)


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


def _say(incoming: Incoming, html: str, outcome: str) -> tuple[str, list[Letter]]:
    return outcome, [Letter(f"react:{incoming.event_id}", Topic.INCOMING, html)]


async def current(rule: Rule, incoming: Incoming) -> Rule | None:
    """An edit can exclude this chat or give another rule priority over this draft."""
    fresh = match(await react_rules.enabled_rules(), incoming)
    if fresh is None or fresh.id != rule.id or fresh.action != "draft":
        return None
    return fresh


async def handle(owner_id: int, incoming: Incoming, rule: Rule) -> tuple[str, list[Letter]]:
    """Outcome for react_log and letters; only the owner gets a message from here."""
    if owner_id == 0:
        raise RuntimeError("OWNER_TELEGRAM_ID not set — refusing to send")
    since = utc_naive_now() - timedelta(hours=1)
    if await react_log.count_since("draft", since, MODEL_OUTCOMES) >= settings.draft_per_hour():
        return "rate_limited", []
    rule = await current(rule, incoming)
    if rule is None:
        return "rule_inactive", []
    if not rule.allow_llm:
        return _say(incoming, notice_html(
            incoming, rule, "Новое сообщение; черновик без модели выключен (нет allow_llm)",
            action="Что сделать: ответьте в чате сами. Нужны черновики — попросите Claude Duet включить "
                   f"allow_llm у правила {rule.id}."),
            "notified_no_llm")
    if not os.environ.get("DUET_APPROVAL_SECRET", ""):
        return _say(incoming, notice_html(
            incoming, rule, "Новое сообщение; черновик не записать: нет DUET_APPROVAL_SECRET",
            action="Что сделать: ответьте в чате сами. Чтобы черновики заработали, настройте "
                   "DUET_APPROVAL_SECRET в боте."),
            "notified_no_secret")
    lines = await react_context.chat_lines(incoming.chat_id, incoming.event_id, HISTORY)
    # Re-read right before the model sees the chat: allow_llm may have been switched off.
    rule = await current(rule, incoming)
    if rule is None or not rule.allow_llm:
        return "rule_inactive", []
    try:
        text = await compose(rule, incoming.chat_title, lines)
    except LLMCallFailed as exc:
        log.warning("react draft: model unavailable for event %s: %s",
                    incoming.event_id, type(exc).__name__)
        return _say(incoming, notice_html(
            incoming, rule, "Новое сообщение; черновик не получился: модель недоступна"),
            "notified_llm_failed")
    if not text:
        return _say(incoming, notice_html(
            incoming, rule, "Новое сообщение; модель вернула пустой черновик"), "notified_empty")
    reply_to = await react_context.source_message_id(incoming.event_id)
    rule = await current(rule, incoming)
    if rule is None or not rule.allow_llm:
        return "rule_inactive", []
    status = await save_in_chat(rule.id, incoming, reply_to, text)
    chat = incoming.chat_title or str(incoming.chat_id)
    if status == "draft_saved":
        return _say(incoming, notice_html(
            incoming, rule, f"Черновик в чате {chat} готов",
            action="Что сделать: откройте чат, проверьте черновик в поле ввода и отправьте сами."),
            "draft_saved")
    if status == "owner_draft_kept":
        return _say(incoming, notice_html(
            incoming, rule, f"В чате {chat} уже есть твой черновик, не трогаю.",
            text, action="Действий не требуется: ваш черновик не тронут, новый вариант показан выше."),
            "owner_draft_kept")
    if status == "rule_inactive":
        return "rule_inactive", []
    return _say(incoming, notice_html(
        incoming, rule, f"Черновик в чат {chat} не записан ({status}).", text),
        "draft_failed")
