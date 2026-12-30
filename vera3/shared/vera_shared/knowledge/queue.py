"""Очередь фактов: мутации событий, идемпотентный ключ, приоритет, повтор и два курсора.

Чистая логика без базы: её используют и разбор очереди, и пульт. `Cursor` один раз
проходит архив по `(received_at, id)` без окна 48 часов. Правки и отзывы старых событий
`received_at` не меняют, поэтому их ведёт отдельный `ChangeCursor` по номеру изменения.
"""
from __future__ import annotations

import hashlib
import json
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
    """Строгая идентичность: пробелы срезаны, пустой аккаунт — None, пустых частей нет."""
    source: str
    account: str | None
    event_id: str
    revision: str

    def __post_init__(self) -> None:
        for name in ("source", "event_id", "revision"):
            value = getattr(self, name).strip()
            if not value:
                raise ValueError(f"SourceRef.{name} is empty")
            object.__setattr__(self, name, value)
        object.__setattr__(self, "account", (self.account or "").strip() or None)

    @property
    def event(self) -> tuple[str, str | None, str]:
        """Событие целиком, без ревизии."""
        return self.source, self.account, self.event_id


def digest(*parts: str | int | None) -> str:
    """JSON, а не склейка через разделитель: разные части не могут дать одну строку."""
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Mutation:
    """Одно изменение события; `seq` растёт на единицу внутри события."""
    ref: SourceRef
    change: Change
    seq: int


@dataclass(frozen=True)
class EventState:
    """Последняя учтённая мутация события. Меняется в одной транзакции со строкой очереди."""
    revision: str
    seq: int
    retracted: bool = False


def queue_key(mutation: Mutation) -> str:
    """Одна строка на мутацию: отзыв той же ревизии и возврат к прежнему тексту — отдельные строки."""
    return digest(*mutation.ref.event, mutation.ref.revision, mutation.change, mutation.seq)


def revision_of(content_text: str, extra: str = "") -> str:
    """Ревизия по содержимому: источник без своих версий всё равно отличает правку от повтора."""
    return digest(content_text, extra)[:16]


def next_mutation(state: EventState | None, ref: SourceRef, *, retracted: bool) -> Mutation | None:
    """None — ставить нечего: ревизию уже ставили, отзыв уже учтён или отзывать нечего."""
    if state is None:
        return None if retracted else Mutation(ref, Change.NEW, 1)
    if retracted:
        return None if state.retracted else Mutation(ref, Change.RETRACTED, state.seq + 1)
    if state.retracted:
        return Mutation(ref, Change.NEW, state.seq + 1)
    return None if state.revision == ref.revision else Mutation(ref, Change.CHANGED, state.seq + 1)


def applies(processed_seq: int, mutation: Mutation) -> bool:
    """Обработка идёт по приоритету, а не по порядку: старше уже обработанной мутации — пропустить.

    `processed_seq` хранится и после отзыва (tombstone), иначе старый NEW оживил бы снятое."""
    return mutation.seq > processed_seq


def state_after(mutation: Mutation) -> EventState:
    return EventState(mutation.ref.revision, mutation.seq, mutation.change is Change.RETRACTED)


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


def rollback_delay(reason: str, tried: int) -> timedelta | None:
    """Only explicit transaction aborts, never timeouts or ambiguous submission errors."""
    if reason not in {"error:SerializationError", "error:DeadlockDetectedError"}:
        return None
    return timedelta(minutes=5 * min(tried, 3))


def after_failure(attempts: int, reason: str, now: datetime) -> Outcome:
    """Лимит попыток действует для всех сбоев, кроме подтверждённого отката БД."""
    tried = attempts + 1
    if pause := rollback_delay(reason, tried):
        return Outcome(QueueStatus.PENDING, reason, tried, now + pause)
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


@dataclass(frozen=True)
class ChangeCursor:
    change_id: int = 0


def advance_changes(cursor: ChangeCursor, change_ids: list[int], *, safe_below: int) -> ChangeCursor:
    """Сдвиг только до `safe_below` — наименьшего номера, который ещё может быть не закоммичен.

    Номера выдаются до коммита: сдвиг на максимум навсегда пропустил бы более медленную транзакцию."""
    ready = [cid for cid in change_ids if cursor.change_id < cid < safe_below]
    return ChangeCursor(max(ready)) if ready else cursor
