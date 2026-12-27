"""Решения без модели (окно 0–0,3 с, T1 §4.3): по полям входящего, без его текста."""
from __future__ import annotations

from datetime import datetime, timedelta

from vera_shared.inbox.contracts import InboxItem
from vera_shared.inbox.routing import TRANSACTION_RULE, RuleHit

ARCHIVE_AFTER = timedelta(days=7)


def by_rule(item: InboxItem, now: datetime) -> RuleHit | None:
    # Финансовые входящие разбирает Финансист (T1 §17.5): диспетчер только передаёт.
    if item.source_kind == "transaction":
        return TRANSACTION_RULE
    if item.task_id:
        return RuleHit("assign", "linked")
    if item.kind == "notification":
        return RuleHit("no_action", "notification")
    if item.occurred_at and item.occurred_at < now - ARCHIVE_AFTER:
        return RuleHit("no_action", "archive")
    return None


# Модель не ответила: показать владельцу, ничего не терять (T1 §4.3, «реакция по правилу»).
FALLBACK = RuleHit("needs_owner", "model_unavailable")
# Служба контекста не ответила, читать нечего: разбор повторится, пустым входящее не считается.
NO_CONTEXT = RuleHit("needs_owner", "context_unavailable")
# Ни переписки, ни сути: модели нечего читать, входящее показывается владельцу.
NO_TEXT = RuleHit("needs_owner", "no_text")
