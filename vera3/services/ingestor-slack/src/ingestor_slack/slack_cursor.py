"""Чистые решения поллера о курсоре и нечитаемых каналах — без БД и часов."""
from __future__ import annotations

import os
from datetime import datetime, timedelta

from vera_shared.ingest_policy import slack_channel_unreadable

# Как часто перепроверять канал, который в прошлый раз оказался нечитаемым.
# Не «никогда»: в канал могут вернуть, и тогда он должен ожить сам.
UNREADABLE_RETRY_H = int(os.environ.get("SLACK_UNREADABLE_RETRY_H", "24"))


def skip_unreadable(last_error: str | None, last_polled_at: datetime | None,
                    now: datetime, retry_after_h: int = UNREADABLE_RETRY_H) -> bool:
    """Пропустить канал в этом прогоне, потому что он не читается?

    Чистая функция — решение принимается по строке прошлой ошибки и времени
    последней попытки, без БД и часов.
    """
    if not slack_channel_unreadable(last_error) or last_polled_at is None:
        return False
    return (now - last_polled_at) < timedelta(hours=retry_after_h)


def newest_ts(messages: list[dict]) -> str | None:
    return max((str(m.get("ts") or "") for m in messages), default="") or None


def newer_than(ts: str, cursor: str | None) -> bool:
    """Все `ts` Slack одной длины, поэтому сравниваются как строки."""
    return not cursor or not cursor[0].isdigit() or ts > cursor


def listing_floor(cursor: str, now: float, lookback_s: float) -> str:
    """Откуда читать историю: от курсора или глубже, чтобы увидеть треды под прочитанными сообщениями."""
    return min(cursor, f"{now - lookback_s:.6f}") if cursor[0].isdigit() else cursor


def oldest_ts(messages: list[dict]) -> str | None:
    return min((str(m["ts"]) for m in messages if m.get("ts")), default=None)


def pick_threads(queue: list, limit: int, live_since: datetime) -> list:
    """Живые треды занимают прогон первыми, четверть мест остаётся давним. Внутри групп порядок очереди сохраняется."""
    live = [t for t in queue if t.last_activity_at >= live_since]
    quiet = [t for t in queue if t.last_activity_at < live_since]
    quiet = quiet[:max(limit // 4, limit - len(live))]
    return live[:limit - len(quiet)] + quiet


def has_unread_replies(last_reply_ts: str | None, latest_reply: str | None) -> bool:
    """`latest_reply` неизвестен, когда корень треда не попал в прочитанную историю: тогда тред надо спросить."""
    return not latest_reply or latest_reply > (last_reply_ts or "")
