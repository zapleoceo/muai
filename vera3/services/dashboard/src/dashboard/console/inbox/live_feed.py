"""Лента входящих на дашборде (T1 §13.3, часть K4): каждое входящее и его шаги.

Шаги читаются из того, что уже есть: колонки `inbox_items` (получено, состояние разбора,
решение, `decision_ms`), попытки очереди `inbox_attempts` и записи `steps`. Шага диспетчера
(D1) нет, пока диспетчер не пишет попыток: он показывается как необязательный, без выдумок.
Текст сообщений не читается — только `summary`.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from vera_shared.inbox import attempts as inbox_attempts
from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxItem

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


def _dispatch(item: InboxItem, tries: list[dict[str, Any]]) -> dict[str, Any]:
    if not tries:
        logged = _logged(item, "dispatch")
        if logged:
            return _step("dispatch", "done" if logged.get("state") == "done" else "active",
                         at=logged.get("at"), ms=logged.get("ms"), optional=True)
        return _step("dispatch", "skipped", optional=True, detail="диспетчер не участвовал")
    last = tries[-1]
    done = last["outcome"] == "ok"
    who = "/".join(str(p) for p in (last.get("model"), last.get("provider")) if p)
    detail = f"{who or last.get('queue') or 'очередь'}, шаг {last.get('step') or 1}"
    if len(tries) > 1:
        detail += f", попыток {len(tries)}"
    if not done:
        detail += f", {last.get('error_kind') or last['outcome']}"
    state = "done" if done else "active" if item.status in ("new", "deciding") else "failed"
    return _step("dispatch", state, at=_iso(last["at"]), ms=sum(t.get("ms") or 0 for t in tries) or None,
                 detail=detail, optional=True)


def timeline(item: InboxItem, tries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    decided = item.status in ("decided", "closed") or bool(item.decided_at)
    started = item.status == "deciding" or item.job_state in DECIDING_JOBS or bool(tries) or decided
    received = _step("received", "done", at=_iso(item.received_at or item.occurred_at))
    triage = _step("triage", "done" if decided or tries else "active" if started else "pending",
                   detail=item.decided_by if decided and item.decided_by else None)
    dispatch = _dispatch(item, tries)
    if decided and dispatch["state"] == "active":
        dispatch["state"] = "done"
    outcome = " · ".join(str(p) for p in (item.decision or item.reaction, item.task_id) if p)
    result = _step("decided", "done" if decided else "pending", at=_iso(item.decided_at),
                   ms=item.decision_ms, detail=outcome or None)
    return [received, triage, dispatch, result]


def _row(item: InboxItem, tries: list[dict[str, Any]]) -> dict[str, Any]:
    title = (item.summary or "").strip()[:140] or " · ".join(p for p in (item.source, item.account) if p)
    return {"id": item.id, "source": item.source, "account": item.account, "kind": item.kind,
            "title": title or "Без описания", "status": item.status, "decision": item.decision,
            "reaction": item.reaction, "sla_state": item.sla_state, "task_id": item.task_id,
            "received_at": _iso(item.received_at or item.occurred_at),
            "steps": timeline(item, tries)}


async def feed(limit: int = LIMIT) -> dict[str, Any]:
    items = await inbox_repo.recent(limit=limit)
    tries = await inbox_attempts.attempts_for([i.id for i in items])
    rows = [_row(i, tries.get(i.id, [])) for i in items]
    etag = hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()[:24]
    return {"items": rows, "etag": etag}
