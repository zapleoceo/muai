"""Переходы карточки Офиса: кто и из какого статуса её переводит, кто получает и теряет аренду.

Функции меняют уже заблокированную строку. Журнал, права и ожидания остаются за вызывающим.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from enum import StrEnum
from typing import Any

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_status import (
    BLOCKED,
    CANCELLED,
    DONE,
    HELD_STATUSES,
    IN_PROGRESS,
    LIVE_STATUSES,
    OPEN,
    RELEASE_STATUSES,
)


class By(StrEnum):
    """Кто переводит карточку."""

    CLAIM = "claim"
    ACCEPT = "handoff_accept"
    LATE = "late_renewal"
    HOLDER = "holder"
    RELEASE = "release"
    QUESTION = "question"
    ANSWER_ACK = "answer_ack"
    RECEIPT = "receipt"
    CANCEL = "cancel"
    VOICE_DENIED = "voice_denied"
    ANSWER = "answer_requeue"
    WATCHDOG = "watchdog"
    JANITOR = "janitor"
    PM = "pm_recovery"
    FORGOTTEN = "executor_forgotten"
    OWNER_CONTINUE = "owner_continue"
    OWNER_START = "owner_start"
    CI = "ci_red"
    REMARK = "review_remark"
    INCIDENT = "ci_incident_resolved"
    BRING_BACK = "release_brought_back"


#: Кто → (из каких статусов, в какие). Чего здесь нет, того карточка не делает.
TRANSITIONS: dict[By, tuple[tuple[str, ...], tuple[str, ...]]] = {
    By.CLAIM: ((OPEN,), (IN_PROGRESS,)),
    By.ACCEPT: ((OPEN,), (IN_PROGRESS,)),
    By.LATE: ((OPEN,), (IN_PROGRESS,)),
    By.HOLDER: (LIVE_STATUSES, HELD_STATUSES),
    By.RELEASE: (LIVE_STATUSES, RELEASE_STATUSES),
    By.QUESTION: (LIVE_STATUSES, (BLOCKED,)),
    By.ANSWER_ACK: ((BLOCKED,), (IN_PROGRESS,)),
    By.RECEIPT: (LIVE_STATUSES, (DONE,)),
    By.CANCEL: (LIVE_STATUSES, (CANCELLED,)),
    By.VOICE_DENIED: (LIVE_STATUSES, (CANCELLED,)),
    By.CI: ((BLOCKED,), (OPEN,)),
    By.REMARK: ((BLOCKED,), (OPEN,)),
    By.INCIDENT: (LIVE_STATUSES, (DONE,)),
    By.BRING_BACK: ((DONE,), (OPEN,)),
    **{by: (LIVE_STATUSES, (OPEN,)) for by in (
        By.ANSWER, By.WATCHDOG, By.JANITOR, By.PM, By.FORGOTTEN, By.OWNER_CONTINUE, By.OWNER_START)},
}

#: Поля аренды группами: `drop_lease` стирает то, что ей назвали.
LEASE = ("lease_holder", "lease_until")
SESSION = ("holder_session", "holder_account")
DEVICE = ("holder_instance", "holder_epoch")
HANDOFF = ("pending_handoff_to",)
CHECKPOINT = ("next_checkpoint_at",)
#: Всё, что принадлежит держателю: это стирает каждый возврат в очередь.
HOLDER = (*LEASE, *SESSION, *DEVICE, *HANDOFF, *CHECKPOINT)


class ForbiddenTransition(TaskBusy):
    """Такого перехода нет в таблице."""


def allowed(by: By, before: str, after: str) -> bool:
    sources, targets = TRANSITIONS[by]
    return before in sources and after in targets


def move(row: RoomTaskRow, to: str, *, by: By) -> str:
    """Перевести карточку. → прежний статус."""
    before = row.status
    if not allowed(by, before, to):
        raise ForbiddenTransition(f"task {row.task_id!r}: {by} cannot move it from {before} to {to}")
    row.status = to
    return before


def give_lease(row: RoomTaskRow, agent: str, *, until: datetime, session: str | None, account: str | None,
               instance: str | None, epoch: int | None) -> None:
    """Новый держатель: прежний `fencing_token` перестаёт действовать."""
    row.fencing_token = (row.fencing_token or 0) + 1
    row.lease_holder, row.lease_until = agent, until
    row.holder_session, row.holder_account = session, account
    row.holder_instance, row.holder_epoch = instance, epoch
    row.recovery_hold = False  # иначе PM и сторож обходили бы карточку, которую уже ведут


def left_by(row: RoomTaskRow) -> dict[str, Any]:
    """Кто держал карточку. Возврат в очередь это сотрёт, поэтому сторож пишет их в журнал."""
    return {name: getattr(row, name) for name in (*SESSION, *DEVICE)}


def resume_lease(row: RoomTaskRow, agent: str, left: Mapping[str, Any]) -> None:
    """Прежний держатель продолжает ту же аренду: `fencing_token` прежний, срок назначит вызывающий."""
    row.lease_holder, row.lease_until = agent, None
    for name in (*SESSION, *DEVICE):
        setattr(row, name, left[name])


def drop_lease(row: RoomTaskRow, fields: Iterable[str]) -> None:
    for name in fields:
        setattr(row, name, None)


def return_to_queue(row: RoomTaskRow, *, by: By, now: datetime) -> str:
    """Карточка снова ждёт исполнителя, от прежнего держателя в ней ничего не остаётся. → прежний статус."""
    before = move(row, OPEN, by=by)
    drop_lease(row, HOLDER)
    row.updated_at = now
    return before
