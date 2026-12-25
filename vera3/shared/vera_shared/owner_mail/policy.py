"""Когда владелец получает сообщение бота: сразу, в рабочее окно или в сводке. Единственное место с этим решением.

Правила владельца от 25.12.2026: docs/owner-mail.md.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum

from vera_shared.timeutil import owner_local

MORNING, EVENING = 8, 22  # часы владельца; между EVENING и MORNING тихо


class Outcome(StrEnum):
    NOW = "now"  # сразу, и ночью
    WINDOW = "window"  # днём сразу, ночью ждёт утра
    DIGEST = "digest"  # строкой в утренней сводке


class Topic(StrEnum):
    ALARM = "alarm"
    ORDER_FAILED = "order_failed"
    CLOSE_URGENT = "close_urgent"
    ANSWER = "answer"
    ORDER_DONE = "order_done"
    QUESTION = "question"
    APPROVAL = "approval"
    AGENT_MESSAGE = "agent_message"
    SENT_FOR_OWNER = "sent_for_owner"
    WAITING_CARDS = "waiting_cards"
    INCOMING = "incoming"
    RULE_CHANGED = "rule_changed"
    CLOSURE = "closure"


OUTCOMES = {
    Topic.ALARM: Outcome.NOW,
    Topic.ORDER_FAILED: Outcome.NOW,
    Topic.CLOSE_URGENT: Outcome.NOW,
    Topic.ANSWER: Outcome.NOW,
    Topic.ORDER_DONE: Outcome.WINDOW,
    Topic.QUESTION: Outcome.WINDOW,
    Topic.APPROVAL: Outcome.WINDOW,
    Topic.AGENT_MESSAGE: Outcome.WINDOW,
    Topic.SENT_FOR_OWNER: Outcome.WINDOW,
    Topic.WAITING_CARDS: Outcome.WINDOW,
    Topic.INCOMING: Outcome.WINDOW,
    Topic.RULE_CHANGED: Outcome.WINDOW,
    Topic.CLOSURE: Outcome.DIGEST,
}


def awake(now: datetime) -> bool:
    return MORNING <= owner_local(now).hour < EVENING


def may_send(topic: Topic, now: datetime) -> bool:
    return OUTCOMES[topic] is Outcome.NOW or awake(now)


def last_morning(now: datetime) -> datetime:
    """Последнее начало рабочего окна, наивный UTC. Сводка берёт закрытое до него."""
    local = owner_local(now)
    start = local.replace(hour=MORNING, minute=0, second=0, microsecond=0)
    if start > local:
        start -= timedelta(days=1)
    return start.astimezone(UTC).replace(tzinfo=None)


def opens_at(topic: Topic, now: datetime) -> datetime:
    """Когда сообщение можно показать, если оно готово сейчас. Наивный UTC."""
    if may_send(topic, now):
        return now
    start = owner_local(last_morning(now)) + timedelta(days=1)
    return start.astimezone(UTC).replace(tzinfo=None)
