"""Карточка Сервер-диспетчера на уже существующих данных: inbox_items и inbox_attempts (только чтение)."""
from __future__ import annotations

import os
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import DateTime, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.inbox import live_dispatcher
from vera_shared.office.dispatcher_names import LEGACY_DISPATCHER, SERVER_DISPATCHER
from vera_shared.timeutil import utc_naive_now

from dashboard.console.agents_contracts import (
    AgentError,
    DispatcherCard,
    DispatcherMode,
)
from dashboard.console.ports import NotAvailable
from dashboard.console.sla import TARGET_S, percentile
from dashboard.console.studio_team import state as studio

WINDOW_H = 24
ERRORS = 5
OK_OUTCOMES = ("ok", "success")
LEGACY_PULSE_SECONDS = 90


def _reason(failed: dict[int, str | None], item_id: int, decided: bool) -> str:
    """Причина срыва: вид первой ошибки попытки; ошибка без вида — failed; без ошибок — slow/undecided."""
    if item_id in failed:
        return failed[item_id] or "failed"
    return "slow" if decided else "undecided"


def _at(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


def _label(value: object, size: int) -> str | None:
    return value[:size] if isinstance(value, str) and value.strip() else None


def _fault(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", value) else None


async def set_dispatcher_mode(mode: DispatcherMode) -> None:
    """Save the owner's choice for D1 without modifying ingestion or delivery."""
    if not live_dispatcher.configured_live():
        raise NotAvailable("Серверный диспетчер не настроен для рабочего режима")
    async with studio.atomic():
        runtime = await studio.find(live_dispatcher.KIND, live_dispatcher.KEY) or {}
        now = utc_naive_now()
        if not live_dispatcher.owner_control_available(runtime, now):
            raise NotAvailable("Служба диспетчера пока не подтвердила управление режимом")
        old = await studio.find(live_dispatcher.CONTROL_KIND, live_dispatcher.KEY) or {}
        if old.get("mode", "live") != mode:
            await studio.put(live_dispatcher.CONTROL_KIND, live_dispatcher.KEY,
                             {"mode": mode, "changed_at": now.isoformat()})


async def _shadow_at(s: AsyncSession) -> datetime | None:
    """Миграция 105 может ещё отсутствовать; отчёт о тени не является пульсом."""
    try:
        async with s.begin_nested():
            return await s.scalar(text("SELECT max(decided_at) AS last_at FROM dispatcher_shadow")
                                  .columns(last_at=DateTime()))
    except SQLAlchemyError:
        return None


async def dispatcher_runtime(s: AsyncSession, now: datetime) -> dict[str, Any]:
    state = await live_dispatcher.read_state(s)
    configured = os.getenv("DISPATCHER_MODE", "").strip().lower()
    requested = configured if configured in ("off", "shadow", "live") else None
    if requested == "live" and state.get("owner_paused"):
        requested = "paused"
    shadow_at = await _shadow_at(s) if requested == "shadow" else None
    legacy_row = await s.get(ConsoleStudioItemRow, ("inbox", "config"))
    legacy = legacy_row.body if legacy_row and isinstance(legacy_row.body, dict) else {}
    legacy_at = _at(legacy.get("checked"))
    legacy_enabled = (legacy.get("enabled") is True
                      and os.getenv("INBOX_LEGACY_TICK", "on").strip().lower() not in ("off", "0", "false", "no"))
    legacy_alive = (legacy_enabled and legacy_at is not None and not legacy.get("error")
                    and 0 <= (now - legacy_at).total_seconds() <= LEGACY_PULSE_SECONDS)
    active = state.get("active") is True
    checked = _at(state.get("checked_at"))
    result: dict[str, Any] = {"requested_mode": requested, "shadow_at": shadow_at,
                             "owner_control_available": state.get("owner_control_available") is True}
    if active or (requested == "live" and not legacy_alive):
        target = state.get("target_s")
        result.update({
            "name": SERVER_DISPATCHER, "host": _label(state.get("host"), 120), "mode": "live",
            "alive": active if checked else None, "pulse_at": checked,
            "pulse_source": "dispatcher_runtime" if checked else "none",
            "queue_name": _label(state.get("queue"), 64), "last_result_at": _at(state.get("last_result_at")),
            "room_status": "ready" if active and state.get("room_status") == "ready" else None,
            "runtime_error": _fault(state.get("error")),
            "item_id": state.get("last_item_id"),
            "target_s": int(target) if type(target) in (int, float) and 1 <= target <= 3600 else TARGET_S,
        })
    elif legacy_enabled:
        fallback_reason = _fault(state.get("error")) if requested == "live" else None
        result.update({
            "name": LEGACY_DISPATCHER, "host": "Vera 3 / vera3-dashboard", "mode": "legacy",
            "alive": legacy_alive if legacy_at else None, "pulse_at": legacy_at,
            "pulse_source": "inbox_worker" if legacy_at else "none",
            "runtime_error": fallback_reason or _fault(legacy.get("error")),
        })
    elif requested in ("shadow", "off"):
        result.update({"mode": requested, "name": SERVER_DISPATCHER if requested == "shadow" else None})
    elif requested == "paused":
        result.update({"mode": "fallback" if legacy.get("enabled") and legacy.get("fast_dispatch") else requested,
                       "name": LEGACY_DISPATCHER})
    return result


async def dispatcher_card(s: AsyncSession, now: datetime) -> DispatcherCard:
    runtime = await dispatcher_runtime(s, now)
    target = runtime.pop("target_s", TARGET_S)
    latest_item = runtime.pop("item_id", None)
    latest_item = latest_item if type(latest_item) is int and latest_item > 0 else None
    since = now - timedelta(hours=WINDOW_H)
    queue = await s.scalar(select(func.count()).select_from(Item)
                           .where(Item.status.in_(("new", "deciding")))) or 0
    items = (await s.execute(select(Item.id, Item.received_at, Item.decided_at)
                             .where(Item.received_at >= since))).all()
    failed: dict[int, str | None] = {}
    for item_id, kind in (await s.execute(
            select(Attempt.item_id, Attempt.error_kind)
            .where(Attempt.at >= since, Attempt.outcome.notin_(OK_OUTCOMES))
            .order_by(Attempt.item_id, Attempt.n))).all():
        failed.setdefault(item_id, kind)  # первая неудачная попытка по номеру n
    waits: list[float] = []
    misses: Counter[str] = Counter()
    due = 0
    for item_id, received, decided in items:
        if received is None:
            continue
        late = (now - received).total_seconds() > target
        if decided is None and not late:
            continue
        due += 1
        wait = max((decided - received).total_seconds(), 0.0) if decided else None
        if wait is not None:
            waits.append(wait)
        if wait is None or wait > target:
            misses[_reason(failed, item_id, decided is not None)] += 1
    waits.sort()
    within = sum(1 for w in waits if w <= target)
    attempts = select(Attempt.model, Attempt.at, Attempt.queue).where(Attempt.outcome.in_(OK_OUTCOMES))
    model_served = None
    if latest_item is not None:
        reported = await s.scalar(select(Item.kv_receipt["dispatcher_model_served"]).where(Item.id == latest_item))
        model_served = _label(reported, 128)
    if runtime.get("mode") == "live":
        attempts = attempts.where(Attempt.item_id == latest_item, Attempt.queue == runtime.get("queue_name"))
    elif runtime.get("mode") == "legacy":
        attempts = attempts.join(Item, Item.id == Attempt.item_id).where(
            Attempt.at >= since, Item.decided_by == LEGACY_DISPATCHER)
    last_ok = (await s.execute(attempts.order_by(Attempt.at.desc(), Attempt.n.desc()).limit(1))).first()
    if not runtime.get("pulse_at") and not runtime.get("mode"):
        pulse = await s.scalar(select(func.max(Attempt.at)))
        runtime.update(pulse_at=pulse, pulse_source="inbox_attempts" if pulse else "none")
    if last_ok and runtime.get("mode") == "legacy":
        runtime["queue_name"] = last_ok.queue
    errors = [AgentError(item_id=r.item_id, at=r.at, queue=r.queue, provider=r.provider, model=r.model,
                         error_kind=r.error_kind)
              for r in (await s.execute(select(Attempt).where(Attempt.outcome.notin_(OK_OUTCOMES))
                                        .order_by(Attempt.at.desc()).limit(ERRORS))).scalars()]
    return DispatcherCard(
        **runtime, model=last_ok.model if last_ok else None, model_at=last_ok.at if last_ok else None,
        model_served=model_served,
        queue=queue, window_h=WINDOW_H, total=due,
        within=within, share_pct=round(100 * within / due, 1) if due else None,
        p50_s=percentile(waits, 50), p90_s=percentile(waits, 90), target_s=target,
        misses=dict(misses), errors=errors)
