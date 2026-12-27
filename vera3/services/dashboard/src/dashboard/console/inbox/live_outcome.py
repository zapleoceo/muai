"""Read-only outcomes for the desktop: match the author and time to the same action."""
from __future__ import annotations

from datetime import datetime

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox.contracts import InboxItem
from vera_shared.inbox.read_policy import Row
from vera_shared.inbox.wake import FAILED
from vera_shared.ingest.event_text import one_line
from vera_shared.timeutil import parse_iso_naive

from dashboard.console.inbox.media_source import display

REACTIONS = {
    "no_action": "Действий не требуется",
    "spam": "Отмечено как спам",
    "expected": "Подтверждено как ожидаемое",
    "reply_needed": "Нужен ответ",
    "needs_owner": "Нужно ваше решение",
    "security_alert": "Проверьте уведомление безопасности",
    "to_finance": "Передано в Финансы",
}
DECISIONS = {"memory": "Сохранено в памяти", "noise": "Действий не требуется", "action": "Нужна реакция"}
RULE_REASONS = {
    "rule:notification": "Служебное уведомление",
    "rule:archive": "Сообщение из архива",
    "rule:no_text": "Содержание недоступно",
    "rule:model_unavailable": "Модель не ответила",
    "rule:context_unavailable": "Не удалось прочитать переписку",
    "rule:low_confidence": "Модели не уверены",
    "rule:second_unavailable": "Модель не уверена",
}


def _actor(by: str | None) -> str | None:
    if not by or by == "kv:receipt":
        return None
    if by.startswith("owner:"):
        return "owner"
    if by.startswith("rule:"):
        return "Правило Офиса"
    if by.startswith("queue:"):
        return "Диспетчер Офиса"
    return "Офис" if by == "office_dashboard" else display(by)


def _iso(at: datetime | None) -> str | None:
    return at.isoformat(timespec="seconds") + "Z" if at else None


def _is_created(item: InboxItem, task: RoomTaskRow) -> bool:
    return task.task_id == (f"vera-inbox-{item.source_ref}" if item.source_kind == "event" else item.source_ref)


def _recorded_at(item: InboxItem, receipt: Row) -> datetime | None:
    if item.reaction == "expected":
        return item.decided_at
    saved = receipt.get("outcome_at")
    if isinstance(saved, str):
        try:
            return parse_iso_naive(saved)
        except ValueError:
            return None
    # `at` старого делегированного документа может быть временем первого разбора.
    if item.job_state in ("specialist", "fallback") and not receipt.get("dispatcher_by"):
        return None
    return item.decided_at


def outcome(item: InboxItem, task: RoomTaskRow | None, receipt: Row) -> Row:
    by, at = item.decided_by, _recorded_at(item, receipt)
    reason = RULE_REASONS.get(by or "") or one_line(display(item.reason or ""), 140)
    if item.reaction == "expected":
        label = REACTIONS["expected"]
    elif task and item.decision == "action":
        if _is_created(item, task):
            label, by, at = "Создана задача", task.created_by, task.created_at
            if item.source_kind == "event":
                label += f" №{item.source_ref}"
        else:
            label = "Связано с задачей"
        reason = ""
    elif item.decision == "pending" or item.status in ("new", "deciding"):
        label = ("Повторы закончились, разбирают DOT и Claude Duet" if item.job_state == FAILED
                 else "Разбирается" if item.status == "deciding" else "Ждёт разбора")
        by = at = None
    elif receipt.get("answer_unresolved"):
        label = "Ответ получен, разбирают DOT и Claude Duet"
    elif item.decision or item.reaction:
        label = REACTIONS.get(item.reaction or "") or DECISIONS.get(item.decision or "", "Решение записано")
    else:
        label, by, at = "Действие не записано", None, None
    return {"label": label, "reason": reason or None, "actor": _actor(by), "at": _iso(at)}


def task_view(task: RoomTaskRow, now: datetime) -> Row:
    live = (task.lease_holder and task.lease_until and task.lease_until > now
            and (task.lease_holder != "vera" or task.holder_session))
    holder = display(task.holder_session or task.lease_holder) if live else None
    state = {"done": "Задача закрыта", "cancelled": "Задача отменена", "blocked": "Заблокирована"}.get(task.status)
    reason = task.waiting_reason
    if task.status == "blocked":
        reason = reason or task.next_action
    if not state:
        if task.waiting_until and task.waiting_until > now:
            state = "Ожидает"
        elif holder:
            state = "Взяли в работу"
        else:
            state = "Сейчас без исполнителя" if task.last_progress_at else "Ещё не взяли"
    return {"id": task.task_id, "room": task.room, "state": state, "holder": holder,
            "reason": one_line(display(reason or ""), 140) or None}
