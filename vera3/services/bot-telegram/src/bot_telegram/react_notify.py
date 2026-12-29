"""Actions "notify" and "digest": what the owner sees in Vera's bot about new messages."""
from __future__ import annotations

import logging
from datetime import timedelta
from functools import partial
from hashlib import sha256

from vera_shared.db import react_feed, react_log
from vera_shared.db.models import EventRow
from vera_shared.db.react_rules import Rule
from vera_shared.owner_mail.box import Letter, posted
from vera_shared.owner_mail.plain import told
from vera_shared.owner_mail.policy import Topic, digest_time
from vera_shared.telegram_react import settings, urgent
from vera_shared.telegram_react.match import Incoming, incoming_from_event
from vera_shared.timeutil import utc_naive_now

from bot_telegram.message_style import Field, Quote, card, link

log = logging.getLogger(__name__)
EXCERPT_CHARS = 200
DIGEST_LINE_CHARS = 100
DIGEST_CHATS = 20
NOTIFIED = react_feed.NOTIFIED
RATE_LIMITED = react_feed.RATE_LIMITED
LIMIT_NOTE = ("О следующих сообщениях до конца часа не пишу. Они сохранены. Действий не требуется; "
              "прочитать их можно во «Входящих»: https://my.zapleo.com/#inbox")
NO_ACTION = "Что сделать: если нужен ответ, откройте сообщение."


def excerpt(text: str, chars: int = EXCERPT_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= chars else text[:chars] + "…"


def incoming_fields(item: Incoming) -> list[Field]:
    return [("От кого", item.sender_name), ("Чат", item.chat_title or item.chat_id)]


def event_link(event_id: int | None) -> str:
    """Link to the message in the Pult; empty when the event is unknown."""
    return f"\n\n{link('Сообщение в Пульте', f'https://my.zapleo.com/#event:{event_id}')}" if event_id else ""


def notice_html(item: Incoming, rule: Rule, action: str = NO_ACTION) -> str:
    return card(f"Новое сообщение по правилу «{rule.name}»", incoming_fields(item),
                [Quote(excerpt(item.text))], note=action) + event_link(item.event_id)


def limit_html(item: Incoming, limit: int) -> str:
    """The message that did not fit is shown: otherwise it is unclear what is being skipped."""
    return card(f"Сообщений по правилам за час больше {limit}", incoming_fields(item),
                [Quote(excerpt(item.text))], note=LIMIT_NOTE)


def urgent_html(item: Incoming, answer: str | None) -> str:
    """The lines are recognised by the inbox (`own_service_notice`): keep them in step."""
    html = card(settings.QUESTION_ANSWER_TITLE if answer else settings.URGENT_TITLE,
                [("От кого", " ".join(item.sender_name.split())[:80] or "Собеседник")],
                [*([answer] if answer else ["Срочная просьба в личном чате.", Quote(told(item.text, EXCERPT_CHARS), "Сообщение")]),
                 Quote("Спасибо, время увидел." if answer else urgent.suggestion(item.text), "Вариант ответа"),
                 "Что сделать: откройте сообщение и ответьте, если нужно."])
    # The final line is a stable service-notice marker.
    return html + event_link(item.event_id) + "\nСобеседнику ничего не отправлено."


async def notify(item: Incoming, rule: Rule, *, answer: str | None = None) -> tuple[str, list[Letter]]:
    """Outcome and letters: one per message within the hourly limit; over it, one note per hour.

    An urgent private message has no limit, only the same words from the same chat come once a clock hour."""
    now = utc_naive_now()
    if rule.instructions == settings.URGENT_PRIVATE:
        # The notice hides codes and links, so the words are compared, not the notices.
        words = " ".join(f"{item.text} {answer or ''}".casefold().split())
        key = f"react-urgent:{item.chat_id}:{sha256(words.encode()).hexdigest()[:16]}:{now:%Y-%m-%dT%H}"
        return (react_feed.GROUPED, []) if await posted(key) else (
            NOTIFIED, [Letter(key, Topic.CLOSE_URGENT, urgent_html(item, answer))])
    since = now - timedelta(hours=1)
    if await react_log.count_since("notify", since, (NOTIFIED,)) >= settings.notify_per_hour():
        silent = await react_feed.outcomes_since(RATE_LIMITED, since)
        return RATE_LIMITED, [] if silent else [
            Letter(f"react-limit:{now:%Y-%m-%dT%H}", Topic.INCOMING, limit_html(item, settings.notify_per_hour()))]
    return NOTIFIED, [Letter(f"react:{item.event_id}", Topic.INCOMING, notice_html(item, rule))]


def digest_html(rule: Rule, items: list[Incoming]) -> str:
    chats: dict[int, list[Incoming]] = {}
    for item in items:
        chats.setdefault(item.chat_id, []).append(item)
    lines = []
    for chat_items in list(chats.values())[:DIGEST_CHATS]:
        first = chat_items[0]
        opening = excerpt(first.text.partition("\n")[0], DIGEST_LINE_CHARS)
        lines.append(f"{first.chat_title or first.chat_id} — {len(chat_items)}: {opening}")
    rest = [f"И ещё чатов: {len(chats) - DIGEST_CHATS}"] if len(chats) > DIGEST_CHATS else []
    return card(f"Сводка по правилу «{rule.name}»",
                [("Сообщений", len(items)), ("Чатов", len(chats))],
                [Quote("\n".join(lines)), *rest],
                note="Действий не требуется: это сводка, сами сообщения сохранены во «Входящих».") + (
        f"\n\n{link('Входящие в Пульте', 'https://my.zapleo.com/#inbox')}")


async def post_due_digests(rules: list[Rule]) -> int:
    """One summary per digest rule once its oldest waiting message is digest_minutes old.

    A summary has its own schedule: what came at night makes one in the morning."""
    now = utc_naive_now()
    if not digest_time(now):
        return 0
    by_id = {rule.id: rule for rule in rules if rule.action == "digest"}
    posted = 0
    for rule_id, waiting in (await react_feed.queued_digests()).items():
        event_ids = [event_id for event_id, _ in waiting]
        rule = by_id.get(rule_id)
        if rule is None:
            # The rule was switched off or changed: its backlog must not surface later.
            await react_feed.close_digest(event_ids, react_feed.QUEUED, react_feed.DROPPED)
            continue
        minutes = max(rule.digest_minutes or 0, settings.MIN_DIGEST_MINUTES)
        if waiting[0][1] > now - timedelta(minutes=minutes):
            continue
        try:
            posted += bool(await react_feed.take_digest(event_ids, partial(_digest_letter, rule)))
        except Exception:  # nothing was taken, the next pass tries again
            log.exception("telegram react: digest for rule %s failed", rule.id)
    return posted


def _digest_letter(rule: Rule, events: list[EventRow]) -> Letter | None:
    items = [item for item in map(incoming_from_event, events) if item is not None]
    return Letter(f"react-digest:{rule.id}:{items[0].event_id}", Topic.INCOMING_DIGEST,
                  digest_html(rule, items)) if items else None
