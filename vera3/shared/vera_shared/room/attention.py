"""Что требует внимания в задаче: одна чистая функция для списка, inbox и сторожа.

Состояние считается только из last_progress_at, next_checkpoint_at, lease_until,
waiting_until и status (плюс явные входы: вопрос владельцу, пауза, время захвата).
Продления аренды (heartbeat) и updated_at в расчёте не участвуют: «жива» аренда
не значит «задача движется». Формулировки — только измеримое («нет обновления
3 ч»), без оценок.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, TypedDict

if TYPE_CHECKING:
    from vera_shared.office.batch_stages import Stage
    from vera_shared.office.wait_alert_routing import BoardWait

from vera_shared.room import release_queue
from vera_shared.room.executor_capacity import quota_only
from vera_shared.room.release_wait import release_ref

DEFAULT_STALE_WINDOW = timedelta(hours=2)

UNASSIGNED, IN_PROGRESS, STALE_PROGRESS, LEASE_EXPIRED = (
    "unassigned", "in_progress", "stale_progress", "lease_expired")
WAITING, NEEDS_OWNER, BLOCKED, PAUSED, DONE, CANCELLED = (
    "waiting", "needs_owner", "blocked", "paused", "done", "cancelled")
RECOVERY_HOLD = "recovery_hold"  # после recover: владелец должен решить о старте
HANDOFF_PENDING = "handoff_pending"  # передача предложена, получатель ещё не принял
ANSWERED = "answered"  # владелец ответил, исполнитель ещё не подтвердил
JIRA = "Jira"  # `question_with` рабочего вопроса: в Офисе его никто не получает
IN_REVIEW = "ждёт проверки"  # работа сдана, помощь не нужна
JIRA_QUESTION = "рабочий вопрос, решается в Jira"
NEEDS_ATTENTION = (UNASSIGNED, STALE_PROGRESS, LEASE_EXPIRED, NEEDS_OWNER, RECOVERY_HOLD)
BoardStage = Literal["new", "work", "check", "release", "waiting", "me", "stuck", "paused", "done"]


class BoardAction(TypedDict):
    role: str
    actor: str | None
    availability: Literal["leased", "reserved", "configured", "unknown"]
    condition: str | None


@dataclass(frozen=True)
class Attention:
    state: str
    label_ru: str
    since: datetime | None
    last_result_at: datetime | None
    last_result_text: str | None
    owner_paused: bool = False
    snoozed_until: datetime | None = None
    question_with: str | None = None  # кто отвечает вместо владельца: PM либо Duet и Dot
    batched: bool = False  # взята вместе с другими: начата ли она, скажет office.batch_stages
    question_blocked: bool = False  # Duet и Dot не ответили и на повтор либо вопрос решается в Jira: в Пульте это блокер
    dependency_blocked: bool = False  # только отображение: битая зависимость
    board_stage: BoardStage | None = None
    board_action: BoardAction | None = None
    board_wait: BoardWait | None = None
    batch_stage: Stage | None = None
    estimate_pending: bool = False
    pm_work_estimate: dict[str, Any] | None = None
    pause_reason: str | None = None  # only populated for operator display


def humanize(delta: timedelta) -> str:
    """«3 ч», «2 ч 15 мин», «1 дн 4 ч»; сокращения не склоняются."""
    minutes = max(int(delta.total_seconds() // 60), 0)
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days} дн {hours} ч" if hours else f"{days} дн"
    if hours:
        return f"{hours} ч {mins} мин" if mins else f"{hours} ч"
    return f"{mins} мин" if mins else "менее минуты"


def _stale_deadline(checkpoint: datetime | None, base: datetime | None) -> datetime | None:
    # A checkpoint at or before the latest claim or progress is no longer due.
    if checkpoint is not None and (base is None or checkpoint > base):
        return checkpoint
    return base + DEFAULT_STALE_WINDOW if base is not None else None


def released_wait(task: Any) -> bool:
    """An explicit task timer survives release; a bare timestamp or executor quota does not prove it."""
    reason = getattr(task, "waiting_reason", None)
    return bool(not task.lease_holder and not getattr(task, "pending_handoff_to", None)
                and task.waiting_until and isinstance(reason, str) and reason.strip() and not quota_only(reason))


def attention(task: Any, now: datetime, *, open_question_at: datetime | None = None,
              paused: bool = False, claimed_at: datetime | None = None,
              answered_at: datetime | None = None, owner_paused: bool = False,
              snoozed_until: datetime | None = None, question_with: str | None = None,
              question_silent_since: datetime | None = None, in_review: bool = False) -> Attention:
    """task — строка RoomTaskRow или любой объект с теми же атрибутами."""
    def make(state: str, label: str, since: datetime | None) -> Attention:
        return Attention(state, label, since, task.last_progress_at,
                         task.last_progress_text,
                         (owner_paused or snoozed_until is not None) and state not in (DONE, CANCELLED),
                         snoozed_until if state not in (DONE, CANCELLED) else None)

    if snoozed_until is not None and snoozed_until <= now:
        snoozed_until = None
    if task.status in (DONE, CANCELLED):
        label = "готово" if task.status == DONE else "отменена"
        return make(task.status, label, task.updated_at)
    if open_question_at is not None and question_with == JIRA:
        return replace(make(WAITING, JIRA_QUESTION, open_question_at), question_with=JIRA, question_blocked=True)
    if open_question_at is not None and question_with and question_silent_since:
        # Only the views show a blocker. For the watchdogs it stays a wait: they must not wake or recover the card.
        return replace(make(WAITING, f"ждёт {question_with}, вопрос открыт {humanize(now - question_silent_since)}",
                            question_silent_since), question_with=question_with, question_blocked=True)
    if open_question_at is not None and question_with:
        return replace(make(WAITING, f"вопрос у {question_with} {humanize(now - open_question_at)}",
                            open_question_at), question_with=question_with)
    if open_question_at is not None:
        return make(NEEDS_OWNER, f"ждёт ответа владельца {humanize(now - open_question_at)}",
                    open_question_at)
    if getattr(task, "recovery_hold", False):
        return make(RECOVERY_HOLD, "после recover требуется проверка запуска",
                    task.updated_at)
    if answered_at is not None:
        return make(ANSWERED,
                    f"ответ получен, ждёт исполнителя {humanize(now - answered_at)}",
                    answered_at)
    if paused:
        return make(PAUSED, "на паузе владельца" if owner_paused else "на паузе исполнителя",
                    None)
    waiting_until = task.waiting_until
    if release_ref(task):
        return make(WAITING, task.waiting_reason, waiting_until)
    if release_queue.queued(task):
        if waiting_until > now:
            return make(WAITING, f"ждёт выпуска у {release_queue.who(task)} до {waiting_until:%Y-%m-%d %H:%M} UTC "
                        f"(ещё {humanize(waiting_until - now)})", waiting_until)
        return make(WAITING, f"выпуск не взят: {release_queue.who(task)}, срок вышел "
                    f"{humanize(now - waiting_until)} назад", waiting_until)
    if task.status == "blocked" and in_review:
        return make(WAITING, IN_REVIEW, task.updated_at)
    if task.status == "blocked":
        return make(BLOCKED, "заблокирована", None)
    if not task.lease_holder:
        if released_wait(task) and not in_review:
            if waiting_until > now:
                return make(WAITING, f"ждёт до {waiting_until:%Y-%m-%d %H:%M} UTC "
                            f"(ещё {humanize(waiting_until - now)})", waiting_until)
            # The deadline is overdue, not proof of a new lease. Keep the existing queue
            # recovery state so the PM can return this card immediately without a new claim.
            kind = "проверки" if getattr(task, "waiting_decision_owner", None) else "ожидания"
            return make(UNASSIGNED, f"срок {kind} вышел {humanize(now - waiting_until)} назад", waiting_until)
        # у задачи без держателя нет heartbeat'ов: updated_at = момент, когда её отпустили
        return make(UNASSIGNED, f"никто не взял {humanize(now - task.updated_at)}",
                    task.updated_at)
    pending_to = getattr(task, "pending_handoff_to", None)
    if pending_to and task.lease_until is not None and task.lease_until > now:
        return make(HANDOFF_PENDING, f"ждёт приёма {pending_to}", None)
    if waiting_until is not None and waiting_until > now:
        return make(WAITING, f"ждёт до {waiting_until:%Y-%m-%d %H:%M} UTC "
                    f"(ещё {humanize(waiting_until - now)})", waiting_until)
    if task.lease_until is None or task.lease_until <= now:
        lease_end = task.lease_until or now
        return make(LEASE_EXPIRED, f"аренда истекла {humanize(now - lease_end)} назад",
                    lease_end)
    if waiting_until is not None:
        return make(STALE_PROGRESS,
                    f"срок ожидания вышел {humanize(now - waiting_until)} назад",
                    waiting_until)
    # Keep the previous result visible, but measure silence from this claim.
    # Only a new claim or accepted handoff counts, never a heartbeat or a rebind.
    base = max((t for t in (task.last_progress_at, claimed_at) if t is not None), default=None)
    deadline = _stale_deadline(task.next_checkpoint_at, base)
    if deadline is not None and deadline <= now:
        last_update = base or deadline
        return make(STALE_PROGRESS, f"нет обновления {humanize(now - last_update)}",
                    deadline)
    return make(IN_PROGRESS, "в работе", base)


def attention_dict(a: Attention) -> dict[str, Any]:
    """Operator-facing view only. Supervision and metrics use the raw Attention."""
    state, label, since = a.state, a.label_ru, a.since
    signal = None
    if a.question_blocked:
        state = BLOCKED
    if state == NEEDS_OWNER:
        signal = "question"
    elif a.owner_paused:
        signal = "deferred"
        # The raw timestamp can describe lease expiry, not the start of a pause.
        state, label, since = PAUSED, "◷ Отложено владельцем", None
        if a.snoozed_until is not None:
            label += f" до {a.snoozed_until:%d.%m.%Y %H:%M} UTC"
    return {"state": state, "label": label, "owner_signal": signal,
            "board_stage": a.board_stage,
            "board_action": a.board_action,
            "estimate_pending": a.estimate_pending,
            "pm_work_estimate": a.pm_work_estimate,
            "owner_paused": a.owner_paused,
            "snoozed_until": a.snoozed_until.isoformat() if a.snoozed_until else None,
            "since": since.isoformat() if since else None,
            "last_result_at": a.last_result_at.isoformat() if a.last_result_at else None}
