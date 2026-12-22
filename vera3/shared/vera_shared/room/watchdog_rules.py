"""Решения сторожа задач: чистая функция без доступа к БД, время приходит аргументом.

Правила (шаг 6):
- аренда истекла — одно событие `lease_expired` на пару (задача, fencing_token);
- аренда истекла и прогресса нет дольше `RECOVERY_FACTOR` длин аренды — задача
  возвращается в `open` (держатель снят, fencing_token прежний: записи старого
  держателя по-прежнему отвергаются); иначе задача остаётся как есть и видна в
  «В работе» с подписью `lease_expired` через attention;
- просрочена контрольная точка или нет прогресса — один запрос исполнителю
  и, если прогресс не появился, одна просьба о помощи в той же карточке.
Пауза, вопрос владельцу, готово и отмена сторожем не трогаются.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from vera_shared.room.attention import (
    IN_PROGRESS,
    LEASE_EXPIRED,
    STALE_PROGRESS,
    Attention,
    humanize,
)

RECOVERY_FACTOR = 2
REVIEW_AFTER = timedelta(minutes=15)
MIN_LEASE = timedelta(seconds=900)  # нижняя граница «длины аренды»: короткая аренда не делает сторож злее


@dataclass(frozen=True)
class Action:
    kind: str  # вид события журнала: lease_expired | watchdog_action
    text: str
    data: dict[str, Any] = field(default_factory=dict)
    reopen: bool = False
    notify: str | None = None  # кому слать сообщение в комнату
    broadcast: bool = False


def lease_length(lease_until: datetime, claimed_at: datetime | None) -> timedelta:
    span = lease_until - claimed_at if claimed_at else MIN_LEASE
    return max(span, MIN_LEASE)


def decide(task: Any, att: Attention, *, now: datetime, claimed_at: datetime | None,
           expired_seen: bool,
           notices: dict[str, datetime | None], mode: str = "off",
           checkpoints: bool = True, escalate: bool = True) -> list[Action]:
    """Для каждой точки текущей аренды хранится время запроса или None после эскалации.
    checkpoints=False — контрольные точки ведёт дисциплина O1 (OFFICE_DISCIPLINE=on).
    escalate=False — на одну точку только запрос держателю."""
    if task.waiting_decision_owner:
        return []
    if att.state == LEASE_EXPIRED and task.lease_until is not None:
        return _expired(task, att, now, claimed_at, expired_seen, mode)
    if checkpoints and att.state in (IN_PROGRESS, STALE_PROGRESS):
        return _checkpoint(task, now, claimed_at, notices, escalate)
    return []


def _expired(task: Any, att: Attention, now: datetime, claimed_at: datetime | None,
             expired_seen: bool, mode: str = "off") -> list[Action]:
    marks = [t for t in (task.last_progress_at, claimed_at) if t is not None]
    base = max(marks) if marks else task.lease_until
    idle = now - base
    limit = RECOVERY_FACTOR * lease_length(task.lease_until, claimed_at)
    reopen = idle >= limit
    out: list[Action] = []
    if mode != "off":
        # режим on (§2.5): сторож только обнаруживает; reopen нет, продолжает владелец через recover
        if not expired_seen:
            out.append(Action("lease_expired", att.label_ru,
                              {"holder": task.lease_holder, "escalated": True}))
            out.append(Action("watchdog_action",
                              f"аренда {task.lease_holder} истекла: нужен recover владельца",
                              {"action": "recovery_pending", "holder": task.lease_holder}))
        return out
    if not expired_seen:
        out.append(Action("lease_expired", att.label_ru,
                          {"holder": task.lease_holder, "escalated": not reopen},
                          broadcast=not reopen))
    if reopen:
        out.append(Action(
            "watchdog_action",
            f"аренда {task.lease_holder} истекла, прогресса нет {humanize(idle)} "
            f"(порог {humanize(limit)}): задача возвращена в open",
            {"action": "reopen", "holder": task.lease_holder}, reopen=True, broadcast=True))
    return out


def _checkpoint(task: Any, now: datetime, claimed_at: datetime | None,
                notices: dict[str, datetime | None], escalate: bool) -> list[Action]:
    base = max((t for t in (claimed_at, task.last_progress_at) if t), default=None)
    cp = task.next_checkpoint_at
    if cp is None or (base and cp <= base):
        cp = base + REVIEW_AFTER if base else None
    if task.waiting_until and (not base or task.waiting_until > base):
        cp = task.waiting_until
    if cp is None or cp > now:
        return []
    mark = cp.isoformat()
    if mark in notices:
        sent = notices[mark]
        if not escalate or sent is None or now < sent + REVIEW_AFTER:
            return []
        return [Action("watchdog_action", "После запроса нет нового результата. "
                       "PM и свободные исполнители, помогите держателю или согласуйте передачу. "
                       "Не перехватывайте живую аренду.",
                       {"action": "escalate", "checkpoint": mark}, broadcast=True)]
    who = task.holder_session or task.lease_holder
    return [Action("watchdog_action", f"{who}, срок обновления прошёл {humanize(now - cp)} назад. "
                   "Запишите прогресс или укажите, какая нужна помощь.",
                   {"action": "checkpoint", "checkpoint": mark, "sent_at": now.isoformat()},
                   notify=task.lease_holder)]
