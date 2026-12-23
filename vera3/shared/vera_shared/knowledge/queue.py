"""Очередь фактов: идемпотентный ключ, вид изменения, приоритет, повтор и курсор всего архива.

Чистая логика без базы: её используют и разбор очереди, и пульт. Курсор идёт по
`(received_at, id)` с начала архива, без окна 48 часов: старое событие, которое
поменялось или отозвано, тоже попадает в очередь.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from vera_shared.backoff import exp_backoff


class Change(StrEnum):
    NEW = "new"
    CHANGED = "changed"
    RETRACTED = "retracted"


class QueueStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"


MAX_ATTEMPTS = 5
RETRY_BASE = timedelta(minutes=5)
RETRY_CAP = timedelta(hours=12)
FRESH_WINDOW = timedelta(days=7)


@dataclass(frozen=True)
class SourceRef:
    source: str
    account: str | None
    event_id: str
    revision: str


def queue_key(ref: SourceRef) -> str:
    """Одна строка очереди на ревизию события. Повторная постановка той же ревизии ничего не добавляет."""
    parts = (ref.source.strip(), (ref.account or "").strip(), ref.event_id.strip(), ref.revision.strip())
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def revision_of(content_text: str, extra: str = "") -> str:
    """Ревизия по содержимому: источник без своих версий всё равно отличает правку от повтора."""
    return hashlib.sha256(f"{content_text}\x1f{extra}".encode()).hexdigest()[:16]


def classify_change(seen_revision: str | None, ref: SourceRef, *, retracted: bool,
                    seen_retracted: bool = False) -> Change | None:
    """None — ставить нечего: ревизию уже ставили, отзыв уже учтён или отзывать нечего."""
    if retracted:
        return None if seen_retracted or seen_revision is None else Change.RETRACTED
    if seen_revision is None or seen_retracted:
        return Change.NEW
    return None if seen_revision == ref.revision else Change.CHANGED


def priority(change: Change, *, importance: int | None, decision: bool,
             occurred_at: datetime, now: datetime) -> int:
    """Меньше — раньше. Отзыв первым: он снимает уже выданные факты. Затем решения, важность и свежесть."""
    if change is Change.RETRACTED:
        return 0
    score = 100
    if decision:
        score -= 40
    score -= 5 * max(0, min(importance or 0, 5))
    if now - occurred_at <= FRESH_WINDOW:
        score -= 20
    if change is Change.CHANGED:
        score -= 10
    return max(score, 1)


@dataclass(frozen=True)
class Outcome:
    status: QueueStatus
    reason: str
    attempts: int
    retry_at: datetime | None


def after_failure(attempts: int, reason: str, now: datetime) -> Outcome:
    """Сбой — повтор с паузой; после MAX_ATTEMPTS строка остаётся failed с причиной для пульта."""
    tried = attempts + 1
    if tried >= MAX_ATTEMPTS:
        return Outcome(QueueStatus.FAILED, reason, tried, None)
    delay = exp_backoff(tried, RETRY_BASE.total_seconds(), cap=RETRY_CAP.total_seconds())
    return Outcome(QueueStatus.PENDING, reason, tried, now + timedelta(seconds=delay))


@dataclass(frozen=True)
class Cursor:
    received_at: datetime | None = None
    event_id: int = 0

    def after(self, received_at: datetime, event_id: int) -> bool:
        if self.received_at is None:
            return True
        return (received_at, event_id) > (self.received_at, self.event_id)


def advance(cursor: Cursor, rows: list[tuple[datetime, int]]) -> Cursor:
    """Курсор двигается только вперёд, порядок пачки не важен."""
    ahead = [row for row in rows if cursor.after(*row)]
    if not ahead:
        return cursor
    received_at, event_id = max(ahead)
    return Cursor(received_at, event_id)
