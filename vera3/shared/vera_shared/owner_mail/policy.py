"""Сообщения бота владельцу: личное уходит сразу в любой час, сводки собираются по расписанию.

Правила владельца от 26.12.2026: docs/owner-mail.md.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum

from vera_shared.timeutil import owner_local

DIGEST_FROM, DIGEST_TO = 8, 22  # расписание сводок, часы владельца


class Topic(StrEnum):
    ALARM = "alarm"
    ORDER_FAILED = "order_failed"
    CLOSE_URGENT = "close_urgent"
    ANSWER = "answer"
    ORDER_DONE = "order_done"
    APPROVAL = "approval"
    WAITING_CARDS = "waiting_cards"
    INCOMING = "incoming"
    RULE_CHANGED = "rule_changed"
    CLOSURE = "closure"


URGENT = (Topic.ALARM, Topic.ORDER_FAILED, Topic.CLOSE_URGENT, Topic.ANSWER)  # в очереди идут первыми


def digest_time(now: datetime) -> bool:
    """Пора ли собирать сводки. Личных сообщений не касается."""
    return DIGEST_FROM <= owner_local(now).hour < DIGEST_TO


def last_morning(now: datetime) -> datetime:
    """Последнее время утренней сводки, наивный UTC. Она берёт закрытое до него."""
    local = owner_local(now)
    start = local.replace(hour=DIGEST_FROM, minute=0, second=0, microsecond=0)
    if start > local:
        start -= timedelta(days=1)
    return start.astimezone(UTC).replace(tzinfo=None)
