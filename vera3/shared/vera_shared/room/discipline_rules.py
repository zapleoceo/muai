"""Дисциплина O1 (T1 §7, решение владельца v4): чистые правила, время приходит аргументом.

- Карточка в работе: отметка не реже 30 мин (своя контрольная точка позже 30 мин не
  ждётся). Пропуск → одно напоминание → через 15 мин без прогресса аренда снимается,
  карточка `open` и предлагается следующему исполнителю с доступом.
- «Ленивый агент»: `blocked` или `open` 15 мин без единого события попытки → подтолкнуть,
  ещё через 15 → эскалировать всем, ещё через 15 → передать. Без чьего-либо разрешения.
Шаги считаются от якоря (последний прогресс или попытка): новая попытка даёт новый якорь
и начинает лестницу заново."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from vera_shared.room.attention import BLOCKED, IN_PROGRESS, STALE_PROGRESS, UNASSIGNED

CHECKPOINT_MAX = timedelta(minutes=30)
RELEASE_AFTER = timedelta(minutes=15)
LAZY_AFTER = timedelta(minutes=15)

Rule = Literal["checkpoint", "lazy"]
StepName = Literal["remind", "release", "nudge", "escalate", "handoff"]
CHECKPOINT_STEPS: tuple[StepName, ...] = ("remind", "release")
LAZY_STEPS: tuple[StepName, ...] = ("nudge", "escalate", "handoff")
#: шаги, после которых карточку берёт следующий исполнитель
HANDOVER_STEPS = frozenset({"release", "handoff"})


@dataclass(frozen=True)
class Step:
    rule: Rule
    step: StepName
    anchor: datetime
    due_at: datetime


def checkpoint_due(base: datetime, next_checkpoint_at: datetime | None) -> datetime:
    cap = base + CHECKPOINT_MAX
    if next_checkpoint_at is None or next_checkpoint_at <= base:
        return cap
    return min(next_checkpoint_at, cap)


def _ladder(rule: Rule, names: tuple[StepName, ...], anchor: datetime,
            starts: list[datetime], done: set[str], now: datetime) -> list[Step]:
    """Только первый несделанный шаг: после простоя лестница идёт по шагу за проход."""
    for name, at in zip(names, starts, strict=True):
        if name not in done:
            return [Step(rule, name, anchor, at)] if at <= now else []
    return []


def rule_for(state: str) -> Rule | None:
    if state in (IN_PROGRESS, STALE_PROGRESS):
        return "checkpoint"
    if state in (BLOCKED, UNASSIGNED):
        return "lazy"
    return None


def due_steps(rule: Rule, *, anchor: datetime, next_checkpoint_at: datetime | None,
              done: set[str], now: datetime) -> list[Step]:
    """Наступивший и ещё не сделанный шаг лестницы для якоря (не больше одного)."""
    if rule == "checkpoint":
        due = checkpoint_due(anchor, next_checkpoint_at)
        return _ladder(rule, CHECKPOINT_STEPS, anchor, [due, due + RELEASE_AFTER], done, now)
    starts = [anchor + LAZY_AFTER * i for i in (1, 2, 3)]
    return _ladder(rule, LAZY_STEPS, anchor, starts, done, now)
