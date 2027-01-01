"""Deterministic routing. No model calls or external I/O during intake."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException

from dashboard.console.department import factories, store
from dashboard.console.studio_team import plans, schedule
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
DUTY = "dep_duty"
GRANT = "dep_grant"
FINAL = ("done", "failed", "cancelled")
STOPPABLE = ("queued", "sending", "running")  # a tool call in progress is not interrupted
_TEXTS = ("memo", "correction")


def _stable(values: object) -> str:
    return json.dumps(values, sort_keys=True, ensure_ascii=False, allow_nan=False)


async def grant(key: str) -> st.Row:
    return await st.find(GRANT, key) or {"id": key, "rev": 0, "tools": [], "documents": []}


async def record(row: st.Row, state: str, stage: str, message: str, **updates: object) -> st.Row:
    at = st.clock()
    entry = {"at": at, "stage": stage, "message": message}
    row = {**row, **updates, "state": state, "at": at, "trace": [*row["trace"], entry]}
    if not row.get("private") or state not in FINAL:
        return await store.save(row)
    async with st.atomic():
        await store.erase_texts(row["id"])
        return await store.save({k: v for k, v in row.items() if k not in _TEXTS})


def _matches(expected: st.Row, data: st.Row) -> bool:
    for key, value in expected.items():
        if key not in data:
            return False
        if isinstance(value, dict) and isinstance(data[key], dict):
            if not _matches(value, data[key]):
                return False
        elif _stable(data[key]) != _stable(value):
            return False
    return True


async def _route(row: st.Row, fixed: st.Row | None = None) -> st.Row:
    choices = [fixed] if fixed else sorted(
        (d for d in await st.rows(DUTY) if d["source"] == row["source"] and d["kind"] == row["kind"]
         and d["enabled"] and d["source"] != "schedule" and _matches(d.get("match", {}), row["data"]["payload"])),
        key=lambda d: (d["priority"], d["id"]))
    if fixed:
        row = {**row, "target_duty": fixed["id"]}
    roster = await plans.roster() if choices else {}
    for duty in choices:
        if not duty.get("enabled", True):
            continue
        key = duty["agent"]
        agent = roster.get(key)
        if not agent or not agent["active"]:
            continue
        access = await grant(key)
        # Economy mode only for scheduled runs of an agent with a prefetch list.
        extra = {"economy": True} if duty.get("source") == "schedule" and access.get("prefetch") else {}
        if duty.get("plan"):
            extra["plan"] = duty["plan"]
        if duty.get("dry_run"):
            extra["dry_run"] = True
        return await record(row, "queued", "route", f"{duty['title']} → {agent['name']}",
                            duty=duty["id"], duty_rev=duty["rev"], agent=key,
                            version=agent["version"], policy_rev=(await st.policy(key))["rev"],
                            grant_rev=access["rev"], prompt=duty["prompt"], **extra)
    if row.get("state") == "unmatched":
        return row
    return await record(row, "unmatched", "route", "Нет подходящей обязанности с включённым агентом")


async def receive(source: str, kind: str, external_id: str, data: st.Row, priority: str) -> tuple[st.Row, bool]:
    """The stored receipt, or a fresh row that is not saved yet. Call inside `st.atomic()`."""
    key = str(uuid5(NAMESPACE_URL, _stable(["department", source, kind, external_id])))
    digest = hashlib.sha256(_stable([data, priority]).encode()).hexdigest()
    if prior := await store.find(key):
        if prior["digest"] != digest:
            raise HTTPException(409, "Этот идентификатор события уже использован с другими данными")
        return prior, False
    now = datetime.now(UTC).isoformat()
    return {"id": key, "source": source, "kind": kind, "external_id": external_id,
            "created": now, "data": data, "priority": priority, "rank": store.RANK, "digest": digest,
            "agent": None, "duty": None, "actions": [], "jobs": [], "trace": [
                {"at": now, "stage": "event", "message": f"{source} · {kind}"},
                {"at": now, "stage": "factory", "message": "Данные подготовлены"}]}, True


async def accept(source: str, kind: str, external_id: str, payload: st.Row, *,
                 fixed: st.Row | None = None, priority: str = "batch") -> st.Row:
    """Duplicates return the original receipt, including unmatched and terminal events."""
    data = factories.normalize(source, kind, payload)
    async with st.atomic():
        row, fresh = await receive(source, kind, external_id, data, priority)
        return await _route(row, fixed) if fresh else row


async def retry(key: str) -> st.Row:
    async with st.atomic():
        row = await store.require(key)
        if row["state"] != "unmatched" or row["source"] in ("schedule", "owner"):
            raise HTTPException(409, "Повторный поиск применим к неназначенному входящему событию")
        return await _route(row)


async def rematch() -> None:
    for seen in await store.rows(states=("unmatched",)):
        try:
            async with st.atomic():
                if not (row := await store.current(seen)) or row["state"] != "unmatched":
                    continue
                if row["source"] in ("schedule", "owner"):
                    fixed = await st.find(DUTY, row["target_duty"]) if row.get("target_duty") else None
                    if fixed:
                        await _route(row, fixed)
                else:
                    await _route(row)
        except Exception as exc:
            log.warning("Department routing %s: %s", seen["id"], type(exc).__name__)


async def _due_one(duty: st.Row, now: str) -> None:
    await accept("schedule", duty["kind"], f"{duty['id']}:{duty['next']}", {"scheduled_at": duty["next"]}, fixed=duty)
    following = schedule.next_time({**duty, "trigger": duty["kind"], "weekday": duty.get("weekday") or 0},
                                   datetime.fromisoformat(now))
    await st.put(DUTY, duty["id"], {**duty, "next": following})


async def due(now: str) -> None:
    """A scheduled event targets its own duty, even if several run at the same time."""
    await schedule.admit_due(DUTY, now, _due_one, source="schedule")
