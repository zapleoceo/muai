"""Сообщения бота владельцу: личное уходит сразу в любой час, сводки собираются по расписанию.

Правила владельца от 26.12.2026: docs/owner-mail.md.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum

from vera_shared.timeutil import owner_local

DIGEST_FROM, DIGEST_TO = 8, 22  # расписание сводок, часы владельца


class Outcome(StrEnum):
    SILENT = "silent"  # прежние сводки закрытий больше не отправляем
    FIRST = "first"  # сразу и раньше остальных в очереди
    NOW = "now"  # сразу
    DIGEST = "digest"  # сводка, её собирают по расписанию


class Topic(StrEnum):
    ALARM = "alarm"
    ORDER_FAILED = "order_failed"
    CLOSE_URGENT = "close_urgent"
    ANSWER = "answer"
    ORDER_DONE = "order_done"
    APPROVAL = "approval"
    WAITING_CARDS = "waiting_cards"
    PERSONAL_WAIT = "personal_wait"
    INCOMING = "incoming"
    INCOMING_DIGEST = "incoming_digest"
    RULE_CHANGED = "rule_changed"
    CLOSURE = "closure"


OUTCOMES = {
    Topic.ALARM: Outcome.FIRST,
    Topic.ORDER_FAILED: Outcome.FIRST,
    Topic.CLOSE_URGENT: Outcome.FIRST,
    Topic.ANSWER: Outcome.FIRST,
    Topic.ORDER_DONE: Outcome.NOW,
    Topic.APPROVAL: Outcome.NOW,
    Topic.INCOMING: Outcome.NOW,
    Topic.RULE_CHANGED: Outcome.NOW,
    Topic.WAITING_CARDS: Outcome.DIGEST,
    Topic.PERSONAL_WAIT: Outcome.DIGEST,
    Topic.CLOSURE: Outcome.SILENT,
    Topic.INCOMING_DIGEST: Outcome.DIGEST,
}


def digest_time(now: datetime) -> bool:
    """Пора ли собирать и отправлять сводки. Личных сообщений не касается."""
    return DIGEST_FROM <= owner_local(now).hour < DIGEST_TO


def last_morning(now: datetime) -> datetime:
    """Последнее время утренней сводки, наивный UTC. Она берёт закрытое до него."""
    local = owner_local(now)
    start = local.replace(hour=DIGEST_FROM, minute=0, second=0, microsecond=0)
    if start > local:
        start -= timedelta(days=1)
    return start.astimezone(UTC).replace(tzinfo=None)
