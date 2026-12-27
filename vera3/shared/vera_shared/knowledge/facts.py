"""Факт слоя знаний: кто/что, значение, время действия, автор, источник и статус. Версии и откат.

Факт — только наблюдаемое утверждение источника. План, намерение или вывод модели
фактом не становится (`NotAFact`): иначе догадка выдавалась бы как подтверждённое.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from vera_shared.knowledge.queue import Change, Mutation, SourceRef, digest


class FactStatus(StrEnum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    DISPUTED = "disputed"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    RETRACTED = "retracted"


FACT_KINDS = frozenset({"observation", "statement", "measurement", "transaction", "decision", "agreement"})
_ALLOWED = {
    FactStatus.PROPOSED: {FactStatus.CONFIRMED, FactStatus.DISPUTED, FactStatus.REJECTED, FactStatus.SUPERSEDED,
                          FactStatus.RETRACTED},
    FactStatus.CONFIRMED: {FactStatus.DISPUTED, FactStatus.REJECTED, FactStatus.SUPERSEDED, FactStatus.RETRACTED},
    FactStatus.DISPUTED: {FactStatus.CONFIRMED, FactStatus.REJECTED, FactStatus.SUPERSEDED, FactStatus.RETRACTED},
    FactStatus.REJECTED: {FactStatus.CONFIRMED},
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


class WrongEvent(ValueError):
    """Ревизия относится к другому событию."""


class StaleRevision(ValueError):
    """Мутация уже учтена с другим содержимым или старше учтённой."""


class SourceUnavailable(ValueError):
    """Исходная ревизия отозвана или недоступна."""


#: Хвост `rule` у факта, записанного по правилу «пустая отметка — рабочее».
UNMARKED_SUFFIX = "+unmarked"

@dataclass(frozen=True)
class Evidence:
    """На чём стоит вывод: факт и точная ревизия источника, которую видели при выводе."""
    fact_id: str
    source: SourceRef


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
    derived_from: tuple[Evidence, ...] = ()
    seq: int = 1
    #: Каким правилом и в каком запуске прохода получен; у фактов модели пусто.
    rule: str | None = None
    run_id: int | None = None
    #: Вопрос, на который отвечает событие: без него короткий ответ ничего не утверждает.
    question: SourceRef | None = None

    @property
    def fact_id(self) -> str:
        """Одно утверждение одного источника — один id для всех его версий."""
        return digest(self.entity_id, self.attribute, *self.source.event)[:20]


def evidence_of(fact: Fact) -> Evidence:
    return Evidence(fact.fact_id, fact.source)


def require_fact(kind: str) -> None:
    """Разбор зовёт до записи. Белый список: незнакомый вид — отказ, а не факт."""
    if kind.strip().casefold() not in FACT_KINDS:
        raise NotAFact(kind)


def move(fact: Fact, status: FactStatus) -> Fact:
    if status not in _ALLOWED[fact.status]:
        raise BadTransition(fact.status, status)
    return replace(fact, status=status, version=fact.version + 1)


def revise(history: list[Fact], value: str, mutation: Mutation) -> list[Fact]:
    """Новая ревизия того же события: прежняя версия — superseded, новая — proposed.

    Повтор учтённой мутации ничего не меняет. После отзыва принимается только новое
    появление события (`Change.NEW`); отозванная версия остаётся отозванной."""
    current = history[-1]
    if mutation.ref.event != current.source.event:
        raise WrongEvent(f"{mutation.ref.event} is not {current.source.event}")
    if any((f.seq, f.source, f.value) == (mutation.seq, mutation.ref, value) for f in history):
        return history
    if mutation.seq <= max(f.seq for f in history):
        raise StaleRevision(f"mutation {mutation.seq} is already recorded")
    reappeared = current.status is FactStatus.RETRACTED and mutation.change is Change.NEW
    if mutation.change is Change.RETRACTED or not (current.status in LIVE or reappeared):
        raise BadTransition(current.status, FactStatus.PROPOSED)
    old = current if reappeared else replace(current, status=FactStatus.SUPERSEDED)
    fresh = replace(current, value=value, source=mutation.ref, seq=mutation.seq,
                    status=FactStatus.PROPOSED, version=current.version + 1)
    return [*history[:-1], old, fresh]


def rollback(history: list[Fact], available: Callable[[SourceRef], bool]) -> list[Fact]:
    """Откат последней ревизии, только если исходная ревизия прежней версии ещё доступна."""
    if (len(history) < 2 or history[-1].status not in LIVE
            or history[-2].status is not FactStatus.SUPERSEDED):
        raise BadTransition(history[-1].status, FactStatus.PROPOSED)
    if not available(history[-2].source):
        raise SourceUnavailable(f"{history[-2].source} cannot be restored")
    restored = replace(history[-2], status=FactStatus.PROPOSED, version=history[-1].version + 1)
    return [*history[:-1], replace(history[-1], status=FactStatus.SUPERSEDED), restored]


def _with_derived(facts: dict[str, Fact], hit: set[str]) -> set[str]:
    grew = True
    while grew:
        more = {fid for fid, f in facts.items()
                if fid not in hit and f.status in LIVE and any(e.fact_id in hit for e in f.derived_from)}
        grew = bool(more)
        hit = hit | more
    return hit


def stale_derived(facts: dict[str, Fact]) -> set[str]:
    """Выводы, чьё основание пропало, снято или сменило ревизию, и всё выведенное из них."""
    def broken(evidence: Evidence) -> bool:
        base = facts.get(evidence.fact_id)
        return base is None or base.status not in LIVE or base.source != evidence.source

    return _with_derived(facts, {fid for fid, f in facts.items()
                                 if f.status in LIVE and any(broken(e) for e in f.derived_from)})


def unconfirmed_basis(facts: dict[str, Fact]) -> set[str]:
    """Выводы, у которых хоть одно основание не confirmed, по цепочке: выдавать их подтверждёнными нельзя."""
    def confirmed(evidence: Evidence) -> bool:
        base = facts.get(evidence.fact_id)
        return base is not None and base.status is FactStatus.CONFIRMED

    return _with_derived(facts, {fid for fid, f in facts.items()
                                 if f.status in LIVE and not all(confirmed(e) for e in f.derived_from)})


def retract_source(facts: dict[str, Fact], mutation: Mutation) -> tuple[dict[str, Fact], set[str]]:
    """Отзыв события: его факты старше отзыва — retracted, всё выведенное из них — тоже.

    Факты более новой мутации опоздавший отзыв не трогает. Возвращает новые факты и id
    всех снятых: по ним пересобираются страницы."""
    if mutation.change is not Change.RETRACTED:
        raise ValueError(f"{mutation.change} is not a retraction")
    hit = _with_derived(facts, {fid for fid, f in facts.items() if f.status in LIVE
                                and f.source.event == mutation.ref.event and f.seq < mutation.seq})
    out = {fid: (move(f, FactStatus.RETRACTED) if fid in hit else f) for fid, f in facts.items()}
    return out, hit
