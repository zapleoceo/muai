"""Факт слоя знаний: кто/что, значение, время действия, автор, источник и статус. Версии и откат.

Факт — только наблюдаемое утверждение источника. План, намерение или вывод модели
фактом не становится (`NotAFact`): иначе догадка выдавалась бы как подтверждённое.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from vera_shared.knowledge.queue import SourceRef


class FactStatus(StrEnum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    DISPUTED = "disputed"
    SUPERSEDED = "superseded"
    RETRACTED = "retracted"


NOT_FACT_KINDS = frozenset({"plan", "intent", "inference", "summary", "opinion"})
_ALLOWED = {
    FactStatus.PROPOSED: {FactStatus.CONFIRMED, FactStatus.DISPUTED, FactStatus.SUPERSEDED, FactStatus.RETRACTED},
    FactStatus.CONFIRMED: {FactStatus.DISPUTED, FactStatus.SUPERSEDED, FactStatus.RETRACTED},
    FactStatus.DISPUTED: {FactStatus.CONFIRMED, FactStatus.SUPERSEDED, FactStatus.RETRACTED},
    FactStatus.SUPERSEDED: set(),
    FactStatus.RETRACTED: set(),
}
LIVE = frozenset({FactStatus.PROPOSED, FactStatus.CONFIRMED, FactStatus.DISPUTED})


class NotAFact(ValueError):
    def __init__(self, kind: str) -> None:
        super().__init__(f"«{kind}» is not a fact and is not stored as one")


class BadTransition(ValueError):
    def __init__(self, old: FactStatus, new: FactStatus) -> None:
        super().__init__(f"fact status {old} cannot become {new}")


@dataclass(frozen=True)
class Fact:
    entity_id: str
    attribute: str
    value: str
    author: str
    source: SourceRef
    unit: str | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    status: FactStatus = FactStatus.PROPOSED
    version: int = 1
    derived_from: tuple[str, ...] = ()

    @property
    def fact_id(self) -> str:
        """Одно утверждение одного источника — один id для всех его версий."""
        parts = (self.entity_id, self.attribute, self.source.source, self.source.account or "",
                 self.source.event_id)
        return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:20]


def require_fact(kind: str) -> None:
    """Разбор зовёт до записи: планы и выводы идут своим путём, не в факты."""
    if kind.strip().casefold() in NOT_FACT_KINDS:
        raise NotAFact(kind)


def move(fact: Fact, status: FactStatus) -> Fact:
    if status not in _ALLOWED[fact.status]:
        raise BadTransition(fact.status, status)
    return replace(fact, status=status, version=fact.version + 1)


def revise(history: list[Fact], value: str, source: SourceRef) -> list[Fact]:
    """Новая ревизия источника: прежняя версия уходит в superseded, новая — proposed. История не теряется."""
    current = history[-1]
    if current.status not in LIVE:
        raise BadTransition(current.status, FactStatus.PROPOSED)
    old = replace(current, status=FactStatus.SUPERSEDED)
    fresh = replace(current, value=value, source=source, status=FactStatus.PROPOSED, version=current.version + 1)
    return [*history[:-1], old, fresh]


def rollback(history: list[Fact]) -> list[Fact]:
    """Откат последней ревизии: живой снова становится предыдущая версия."""
    if (len(history) < 2 or history[-1].status not in LIVE
            or history[-2].status is not FactStatus.SUPERSEDED):
        raise BadTransition(history[-1].status, FactStatus.PROPOSED)
    restored = replace(history[-2], status=FactStatus.PROPOSED, version=history[-1].version + 1)
    return [*history[:-1], replace(history[-1], status=FactStatus.SUPERSEDED), restored]


def _same_event(a: SourceRef, b: SourceRef) -> bool:
    """Отзыв касается события целиком, любой его ревизии."""
    return (a.source, a.account or "", a.event_id) == (b.source, b.account or "", b.event_id)


def retract_source(facts: dict[str, Fact], event: SourceRef) -> tuple[dict[str, Fact], set[str]]:
    """Отзыв события: его факты — retracted, а всё выведенное из них по цепочке — тоже.

    Возвращает новые факты и id всех снятых: по ним пересобираются страницы."""
    hit = {fid for fid, f in facts.items() if f.status in LIVE and _same_event(f.source, event)}
    grew = True
    while grew:
        more = {fid for fid, f in facts.items()
                if fid not in hit and f.status in LIVE and hit.intersection(f.derived_from)}
        grew = bool(more)
        hit |= more
    out = {fid: (move(f, FactStatus.RETRACTED) if fid in hit else f) for fid, f in facts.items()}
    return out, hit
