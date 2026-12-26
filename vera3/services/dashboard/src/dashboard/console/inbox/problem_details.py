"""Describe a live problem from its own Room events, never from the current assignee alone."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import case, func, select, tuple_
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.redact_view import redact_view

_KINDS = ("blocked", "unblocked", "released", "claimed", "handoff_accept",
          "lease_expired", "recovered", "start_approved", "resumed")
_CHANGES = ("waiting", "wait_resolved", "question", "answered", "ack_answer", "paused", "handoff_offer")
_PARKABLE = {"blocked", "unassigned", "answered", "lease_expired", "stale_progress", "handoff_pending"}
_NO_ACK = {"получатель не подтвердил получение", "получатель не принял передачу задачи"}


def _time(at: datetime | None) -> str | None:
    return at.isoformat(timespec="microseconds") + "Z" if at else None


def _who(event: Event | None) -> str | None:
    value = (event.session or event.agent) if event else None
    return redact_view(value) if value else None


def _describe(task: dict, since: datetime | None, events: list[Event]) -> dict[str, Any]:
    state = task["state"]
    latest = {e.kind: e for e in events}
    held = next((e for e in events if e.kind in ("claimed", "handoff_accept")), None)
    executor = task["holder"] or _who(held)
    actor = None
    at = since
    event = None
    unaccepted = False
    if state == "blocked":
        # A claim can take over an existing block. A release to open or an explicit
        # resume ends it. Never use the explanation from a previous episode.
        change = next((e for e in events if e.kind in ("blocked", "released", "unblocked", "resumed")), None)
        if change and (change.kind == "blocked" or
                       (change.kind == "released" and (change.data or {}).get("status") == "blocked")):
            event = change
            actor = _who(event)
            at = event.at
        reason = (event.text or "").strip() if event else ""
        if not reason:
            reason = "При блокировке причину не указали."
        unaccepted = bool(event and event.agent == "vera" and not event.session and reason.casefold() in _NO_ACK)
        if unaccepted:
            executor = None
            reason = "Получатель не подтвердил приём задачи. Передача остановлена."
        elif event and (not held or event.id >= held.id):
            executor = actor if event.agent not in {"owner", "watchdog"} else _who(held)
    elif state == "lease_expired":
        expiry = latest.get("lease_expired")
        if expiry and (not held or expiry.id > held.id):
            event = expiry
        reason = "Срок назначения истёк. Исполнитель не продлил его и не закрыл задачу."
    elif state == "recovery_hold":
        event = latest.get("recovered")
        actor = _who(event)
        at = event.at if event else since
        reason = "Предыдущий запуск остановлен. Требуется проверка результата перед повторным запуском."
    else:
        reason = ("Истёк срок ожидания. " + task["wait"] if task.get("wait_elapsed") and task.get("wait")
                  else "К контрольному сроку не поступил отчёт о результате работы.")
    return {"kind": state, "reason": redact_view(reason)[:1600], "actor": actor, "at": _time(at),
            "event_id": event.id if event else None, "unaccepted": unaccepted,
            "executor": redact_view(executor) if executor else None, "next": task.get("next")}


def dependency_problem(task: dict) -> dict[str, Any]:
    """A computed dependency block has no Room event, blocking actor or executor."""
    return {"kind": task["state"], "reason": redact_view(task["attention_reason"] or task["state_label"])[:1600],
            "actor": None, "at": None, "event_id": None, "unaccepted": False, "executor": None,
            "next": task.get("next")}


async def explain_problems(entries: dict[tuple[str, str], tuple[dict, datetime | None]]) -> None:
    if not entries:
        return
    async with get_session() as db:
        grouped = await _recent_events(db, list(entries))
        missed = {}
        for key, (task, since) in entries.items():
            task["problem"] = _describe(task, since, grouped.get(key, []))
            if task["problem"]["unaccepted"]:
                missed[key] = task["problem"]
        if missed:
            recipients = select(Message.room, Message.task_id, Message.to_agent, Message.created_at).where(
                tuple_(Message.room, Message.task_id).in_(list(missed)),
                Message.message_id == "dispatch-" + Message.task_id, Message.from_agent == "vera",
                Message.status == "request")
            for room, key, recipient, at in await db.execute(recipients):
                if recipient and _time(at) <= missed[room, key]["at"]:
                    missed[room, key]["executor"] = redact_view(recipient)


async def _recent_events(db, keys):
    ids = select(func.max(Event.id)).where(
        tuple_(Event.room, Event.task_id).in_(keys), Event.kind.in_(_KINDS)
    ).group_by(Event.room, Event.task_id, Event.kind)
    grouped: dict[tuple[str, str], list[Event]] = {}
    for event in await db.scalars(select(Event).where(Event.id.in_(ids)).order_by(Event.id.desc())):
        grouped.setdefault((event.room, event.task_id), []).append(event)
    return grouped


async def _parked_reasons(db, keys) -> dict[tuple[str, str], str]:
    """A watchdog check that found nobody to ask keeps its reason until the card changes."""
    if not keys:
        return {}
    ids = select(func.max(Event.id)).where(
        tuple_(Event.room, Event.task_id).in_(keys), Event.kind.in_((*_KINDS, *_CHANGES, "watchdog_action"))
    ).group_by(Event.room, Event.task_id)
    return {(event.room, event.task_id): redact_view(event.text)[:1600]
            for event in await db.scalars(select(Event).where(Event.id.in_(ids)))
            if event.text and (event.data or {}).get("parked")}


async def active_reasons(db, labels) -> dict[tuple[str, str], str]:
    """Current reason for the board and Inbox, with no per-task database reads."""
    labels = {key: label for key, label in labels.items()
              if not getattr(label, "dependency_blocked", False)}
    blocked = [key for key, label in labels.items() if label.state == "blocked"]
    waiting = [key for key, label in labels.items() if label.state in {"unassigned", "answered"}]
    reasons = {}
    if blocked:
        events = await _recent_events(db, blocked)
        reasons.update({key: _describe({"state": "blocked", "holder": None}, None,
                                       events.get(key, []))["reason"] for key in blocked})
    if waiting:
        body = Item.body
        room, task = body["room"].as_string(), body["task"].as_string()
        state, warning = body["state"].as_string(), body["warning"].as_string()
        rows = await db.execute(select(room, task, case(
            (state.in_(("waiting_executor", "waiting_model")), body["reason"].as_string())), warning).where(
            Item.kind == "inbox_delivery", tuple_(room, task).in_(waiting),
        ).order_by(body["at"].as_string()))
        reasons.update({(r, k): redact_view(" ".join(filter(None, texts)))[:1600]
                        for r, k, *texts in rows if any(texts)})
    for key, reason in (await _parked_reasons(
            db, [key for key, label in labels.items() if label.state in _PARKABLE])).items():
        if key in blocked:
            reasons[key] = f"{reasons[key]} {reason}"
        else:
            reasons.setdefault(key, reason)
    return reasons
