"""Actions "notify" and "digest": what the owner sees in Vera's bot about new messages."""
from __future__ import annotations

import logging
from datetime import timedelta
from html import escape

from aiogram import Bot
from vera_shared.db import react_feed, react_log
from vera_shared.db.react_rules import Rule
from vera_shared.telegram_react import settings, urgent
from vera_shared.telegram_react.match import Incoming, incoming_from_event
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
EXCERPT_CHARS = 200
DIGEST_LINE_CHARS = 100
DIGEST_CHATS = 20
NOTIFIED = react_feed.NOTIFIED
RATE_LIMITED = react_feed.RATE_LIMITED
LIMIT_NOTE = ("Лимит уведомлений о новых сообщениях на этот час исчерпан — остальные "
              "пропускаю молча. Сами сообщения сохранены.")


def excerpt(text: str, chars: int = EXCERPT_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= chars else text[:chars] + "…"


def notice_html(item: Incoming, rule: Rule) -> str:
    return (f"<b>Новое сообщение по правилу «{escape(rule.name)}»</b>\n"
            f"От: {escape(item.sender_name or '—')}\n"
            f"Чат: {escape(item.chat_title or str(item.chat_id))}\n"
            f"<pre>{escape(excerpt(item.text))}</pre>")


async def notify(bot: Bot, owner_id: int, item: Incoming, rule: Rule, *, answer: str | None = None) -> str:
    """One message to the owner, within the hourly limit; over it, one note per hour."""
    since = utc_naive_now() - timedelta(hours=1)
    if await react_log.count_since("notify", since, (NOTIFIED,)) >= settings.notify_per_hour():
        if await react_feed.outcomes_since(RATE_LIMITED, since) == 0:
            await bot.send_message(owner_id, LIMIT_NOTE)
        return RATE_LIMITED
    if rule.instructions == settings.URGENT_PRIVATE:
        sender = escape(" ".join(item.sender_name.split())[:80] or "Собеседник")
        title = settings.QUESTION_ANSWER_TITLE if answer else settings.URGENT_TITLE
        summary = f"{escape(answer)}\n\n" if answer else ""
        reply = escape("Спасибо, время увидел." if answer else urgent.suggestion(item.text))
        await bot.send_message(owner_id, f"<b>{title}</b>\nОт кого — {sender}\n\n{summary}"
                               f"Вариант ответа\n<pre>{reply}</pre>\nСобеседнику ничего не отправлено.",
                               disable_web_page_preview=True)
    else:
        await bot.send_message(owner_id, notice_html(item, rule))
    return NOTIFIED


def digest_html(rule: Rule, items: list[Incoming]) -> str:
    chats: dict[int, list[Incoming]] = {}
    for item in items:
        chats.setdefault(item.chat_id, []).append(item)
    lines = [f"<b>Сводка по правилу «{escape(rule.name)}»</b>: сообщений — {len(items)}, "
             f"чатов — {len(chats)}"]
    for chat_items in list(chats.values())[:DIGEST_CHATS]:
        first = chat_items[0]
        opening = excerpt(first.text.partition("\n")[0], DIGEST_LINE_CHARS)
        lines.append(f"• {escape(first.chat_title or str(first.chat_id))} — {len(chat_items)}: "
                     f"{escape(opening)}")
    if len(chats) > DIGEST_CHATS:
        lines.append(f"…и ещё чатов: {len(chats) - DIGEST_CHATS}")
    return "\n".join(lines)


async def send_due_digests(bot: Bot, owner_id: int, rules: list[Rule]) -> int:
    """One summary per digest rule once its oldest waiting message is digest_minutes old."""
    by_id = {rule.id: rule for rule in rules if rule.action == "digest"}
    sent = 0
    for rule_id, waiting in (await react_feed.queued_digests()).items():
        event_ids = [event_id for event_id, _ in waiting]
        rule = by_id.get(rule_id)
        if rule is None:
            # The rule was switched off or changed: its backlog must not surface later.
            await react_feed.close_digest(event_ids, react_feed.QUEUED, react_feed.DROPPED)
            continue
        minutes = max(rule.digest_minutes or 0, settings.MIN_DIGEST_MINUTES)
        if waiting[0][1] > utc_naive_now() - timedelta(minutes=minutes):
            continue
        # Taken before sending: a second worker or a later pass finds nothing left to send.
        taken = await react_feed.take_digest(event_ids)
        events = await react_feed.events_by_ids(taken)
        items = [item for item in map(incoming_from_event, events) if item is not None]
        if not items:
            continue
        try:
            await bot.send_message(owner_id, digest_html(rule, items))
        except Exception:
            # Telegram may have accepted it: a second summary is worse than a missing one.
            log.exception("telegram react: digest for rule %s, delivery unknown", rule.id)
            await react_feed.close_digest(taken, react_feed.DIGESTED, react_feed.UNKNOWN)
            continue
        sent += 1
    return sent
