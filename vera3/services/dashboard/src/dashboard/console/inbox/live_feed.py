"""Лента рабочего стола: краткий результат и раскрываемые шаги разбора."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime
from typing import Any

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import attempts as inbox_attempts
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import finance_source
from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxItem
from vera_shared.inbox.media_source import display
from vera_shared.inbox.read_policy import (
    CHANNELS,
    NAMES,
    SYSTEM,
    VERANDA_REASON,
    Row,
    channel,
    describe_preview,
    veranda_mail,
    visible,
    work,
)
from vera_shared.ingest.event_text import one_line
from vera_shared.office.intake_common import office_room
from vera_shared.office.mail_intake.ci_decision import UNCONFIRMED_COPY, reason_text
from vera_shared.timeutil import utc_naive_now

from dashboard.console.areas import area_of, load_rules
from dashboard.console.finance import inbox_results, scope
from dashboard.console.financier.event_queue import event_results
from dashboard.console.inbox import ci_journal
from dashboard.console.inbox.live_outcome import outcome, task_view
from dashboard.console.inbox.served_model import confirmed_model, same_model

LIMIT = 30
LABELS = {"received": "Получено", "triage": "Разбор", "dispatch": "Диспетчер", "decided": "Решение"}
DECIDING_JOBS = {"specialist", "fallback"}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


def _logged(item: InboxItem, name: str) -> dict[str, Any]:
    """Последняя запись `steps` с этим именем (их пишет диспетчер, add_step)."""
    return next((s for s in reversed(item.steps) if isinstance(s, dict) and s.get("step") == name), {})


def _step(name: str, state: str, *, at: str | None = None, ms: int | None = None,
          detail: str | None = None, optional: bool = False) -> dict[str, Any]:
    return {"step": name, "label": LABELS[name], "state": state, "at": at, "ms": ms,
            "detail": detail, "optional": optional}


def _answered(item: InboxItem, last: dict[str, Any]) -> str:
    """Модель попытки — это запрос. Ответившую подтверждает только квитанция."""
    asked, provider = str(last.get("model") or ""), last.get("provider")
    route = "/".join(str(p) for p in (asked, provider) if p)
    if last["outcome"] != "ok":
        return route
    served = confirmed_model(item.model_served, last.get("at"), item.decided_at)
    if not asked:
        return f"ответила {served}" if served else route
    if not served:
        return f"запрошена {route}, провайдер не подтвердил модель ответа"
    if same_model(asked, served):
        return route
    return f"ответила {served}, запрошена {route}"


def _dispatch(item: InboxItem, tries: list[dict[str, Any]]) -> dict[str, Any]:
    if not tries:
        logged = _logged(item, "dispatch")
        if logged:
            return _step("dispatch", "done" if logged.get("state") == "done" else "active",
                         at=logged.get("at"), ms=logged.get("ms"), optional=True)
        return _step("dispatch", "skipped", optional=True, detail="Участие диспетчера не записано")
    last = tries[-1]
    done = last["outcome"] == "ok"
    who = _answered(item, last)
    detail = f"{who or last.get('queue') or 'очередь'}, шаг {last.get('step') or 1}"
    if len(tries) > 1:
        detail += f", попыток {len(tries)}"
    if not done:
        detail += f", {last.get('error_kind') or last['outcome']}"
    state = "done" if done else "active" if item.status in ("new", "deciding") else "failed"
    return _step("dispatch", state, at=_iso(last["at"]), ms=sum(t.get("ms") or 0 for t in tries) or None,
                 detail=detail, optional=True)


def timeline(item: InboxItem, tries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    decided = bool(item.decided_at or item.reaction == "expected"
                   or (item.decision != "pending" and (item.decision or item.reaction)))
    started = item.status == "deciding" or item.job_state in DECIDING_JOBS or bool(tries) or decided
    received = _step("received", "done", at=_iso(item.received_at or item.occurred_at))
    triage = _step("triage", "done" if decided or tries else "active" if started else "pending",
                   detail=display(item.decided_by) if decided and item.decided_by else None)
    dispatch = _dispatch(item, tries)
    if decided and dispatch["state"] == "active":
        dispatch["state"] = "done"
    recorded = item.decision or item.reaction
    result = _step("decided", "done" if decided else "pending", at=_iso(item.decided_at),
                   ms=item.decision_ms, detail=recorded or None)
    return [received, triage, dispatch, result]


async def _tasks(items: list[InboxItem]) -> dict[str, RoomTaskRow]:
    keys = {item.task_id for item in items if item.task_id}
    if not keys:
        return {}
    rules = load_rules()
    async with get_session() as session:
        rows = await session.scalars(select(RoomTaskRow).where(
            RoomTaskRow.room == office_room(), RoomTaskRow.task_id.in_(keys)))
        return {r.task_id: r for r in rows if area_of(r, rules) == "personal"}


async def _origins(items: list[InboxItem]) -> tuple[dict[str, tuple[str, str, Row]], dict[int, dict], dict[int, str]]:
    ids = [int(i.source_ref) for i in items if i.source_kind == "event" and i.source_ref.isdecimal()]
    events = {}
    if ids:
        chats = await repo.work_chats()
        for row in await repo.events(ids=ids, sources=CHANNELS + SYSTEM):
            if visible(row) and not work(row, chats):
                source = channel(row["source"])
                preview, _, party = describe_preview(row)
                title = "" if preview in (NAMES[source], party) else preview
                receipt = row["receipt"] or {}
                if veranda_mail(row):
                    receipt = {**receipt, "_project_mail": True}
                events[str(row["id"])] = (NAMES[source], title, receipt)
    tx_ids = [i.tx_id for i in items if i.source_kind == "transaction" and i.tx_id]
    transactions: dict[int, dict] = {}
    results: dict[int, str] = {}
    if tx_ids and finance_source.shown():
        refs = await scope.confirmed_refs()
        transactions = await finance_source.visible(tx_ids, refs)
        results = await inbox_results.results(items, transactions, refs)
    selected = {int(i.source_ref): i.id for i in items if i.source_kind == "event"
                and i.source_ref in events and i.reaction == "to_finance" and not events[i.source_ref][2].get("_project_mail")}
    results.update({selected[k]: v for k, v in (await event_results(list(selected))).items()})
    return events, transactions, results


def _title(item: InboxItem, origin_title: str = "") -> str:
    title = (item.summary or "").strip() or origin_title
    return one_line(display(title), 140) or "Содержание недоступно"


def _row(item: InboxItem, tries: list[dict[str, Any]], now: datetime,
         title: str, source: str, task: RoomTaskRow | None, receipt: Row) -> dict[str, Any]:
    return {"id": item.id, "source": source, "title": title, "status": item.status,
            "sla_state": item.sla_state, "outcome": outcome(item, task, receipt),
            "task": task_view(task, now) if task else None,
            "received_at": _iso(item.received_at or item.occurred_at),
            "steps": timeline(item, tries)}


async def feed(limit: int = LIMIT) -> dict[str, Any]:
    # Берём запас для скрытых источников. Шаги читаем только для видимых строк.
    items = await inbox_repo.recent(limit=limit * 2)
    tasks = await _tasks(items)
    events, transactions, results = await _origins(items)
    shown: list[tuple[InboxItem, str, str, RoomTaskRow | None, Row]] = []
    for item in items:
        task = tasks.get(item.task_id or "")
        if item.source_kind == "event" and item.source_ref in events:
            source, preview, receipt = events[item.source_ref]
            if receipt.get("_project_mail") and item.reaction == "to_finance":
                item = replace(item, reaction="no_action", decision="memory", reason=VERANDA_REASON)
            shown.append((item, _title(item, preview), source, task, receipt))
        elif item.source_kind == "transaction" and item.tx_id in transactions:
            shown.append((item, _title(item, transactions[item.tx_id]["text"]), "Финансы", task, {}))
        elif item.source_kind == "system" and task:
            shown.append((item, _title(item, task.title or ""), "Офис", task, {}))
        if len(shown) == limit:
            break
    tries = await inbox_attempts.attempts_for([i.id for i, *_ in shown])
    ci = await ci_journal.for_receipts({
        int(i.source_ref): key for i, _, _, _, receipt in shown
        if i.source_kind == "event" and i.source_ref.isdecimal() and isinstance(key := receipt.get("ci_key"), str)
    })
    now = utc_naive_now()
    rows = [_row(i, tries.get(i.id, []), now, title, source, task, receipt)
            for i, title, source, task, receipt in shown]
    for row, (item, _, _, _, receipt) in zip(rows, shown, strict=True):
        if item.source_kind == "event" and item.source_ref.isdecimal() and (check := ci.get(int(item.source_ref))):
            if receipt.get("ci_reason") == UNCONFIRMED_COPY:
                check = {**check, "reason": reason_text(check["decision"], UNCONFIRMED_COPY)}
            row["ci"] = check
            label = "Сверено с GitHub" if check["proof"]["checked"] else "GitHub не подтвердил попытку"
            row["outcome"] = {"label": label, "reason": check["reason"], "actor": None, "at": None}
    for entry in rows:
        if result := results.get(entry["id"]):
            entry["outcome"] = {"label": "Результат разбора", "reason": result, "actor": None, "at": None}
    etag = hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()[:24]
    return {"items": rows, "etag": etag}
