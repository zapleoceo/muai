"""Owner console endpoints for event rules, capabilities and trace inspection."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import Field, StringConstraints
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import session, studio_broker
from dashboard.console.actions import require_same_origin
from dashboard.console.department import (
    decision,
    documents,
    economy,
    factories,
    listener,
    routing,
    store,
    worker,
)
from dashboard.console.studio_team import api as studio
from dashboard.console.studio_team import plans, schedule, scheduler
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/console/api/department", dependencies=[Depends(session.require_console)])
WRITE = [Depends(require_same_origin)]
Key = Annotated[str, Path(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]
Kind = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT_CHARS)]
Prompt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT_CHARS)]


class Duty(plans.ScheduleFields):
    rev: int = Field(ge=0)
    title: Title
    agent: plans.Key
    source: str
    kind: Kind
    enabled: bool
    audience: Literal["shared", "dot", "claude-duet"] | None = None
    match: st.Row = Field(default_factory=dict)
    priority: int = Field(ge=0, le=1000)
    prompt: Prompt


class Grants(plans.Form):
    rev: int = Field(ge=0)
    tools: list[str]
    documents: list[str]
    # Economy mode of scheduled runs. None keeps the saved list, [] switches the mode off.
    prefetch: list[decision.Action] | None = None


class Incoming(plans.Form):
    source: str
    kind: Kind
    external_id: Title
    payload: st.Row


class Manual(plans.Form):
    agent: plans.Key
    version: int
    prompt: Prompt
    priority: Literal["interactive", "batch"]
    request_id: Title
    dry_run: bool = False  # проба: чтения и модель настоящие, операции записи не исполняются


def _factory(source: str) -> None:
    if source not in {f["id"] for f in factories.catalog()}:
        raise HTTPException(422, "Неизвестная фабрика")


def _summary(row: st.Row) -> st.Row:
    result = {k: v for k, v in row.items() if k not in {"data", "prompt", "digest", "actions", "pending", "memo"}}
    result["actions"] = [{"tool": a["tool"], "status": a["status"]} for a in row["actions"]]
    return result


@router.get("")
async def department() -> st.Row:
    team = await studio.directory()
    hidden = team["templates"]["agents"]
    members = [{**{k: a[k] for k in ("agent_def_id", "name", "version", "active")}, "role": a["policy"]["role"]}
               for a in team["agents"] if a["agent_def_id"] not in hidden]
    docs = [{k: d[k] for k in ("id", "title", "rev")} for d in await st.rows("document")]
    latest = await store.rows(80)
    active = await store.rows(states=("unmatched", *worker.ACTIVE))
    rows = {e["id"]: e for e in [*latest, *active]}
    return {"factories": factories.catalog(), "subscriptions": listener.events(), "agents": members,
            "duties": team["duties"], "grants": team["grants"],
            "documents": docs, "scheduler_enabled": scheduler.schedule_enabled(),
            "events": [_summary(row) for row in rows.values()]}


@router.post("/duties/{key}", dependencies=WRITE)
async def save_duty(key: Key, body: Duty) -> st.Row:
    data = body.model_dump()
    if body.source == "schedule":
        if body.match:
            raise HTTPException(422, "Фильтр данных применим только к входящим событиям")
        if body.kind not in schedule.TIME_KINDS:
            raise HTTPException(422, "Укажите вид расписания")
        if (body.kind == "weekly") != (body.weekday is not None):
            raise HTTPException(422, "День недели нужен только для еженедельного запуска")
    else:
        _factory(body.source)
        data.update(dict.fromkeys(schedule.FIELDS), next=None)
    async with st.atomic():
        await plans.current(body.agent)
        previous = await st.find(routing.DUTY, key)
        if body.audience is None:
            data["audience"] = previous.get("audience", "shared") if previous else "shared"
        if body.source == "schedule":
            following = plans.prepare_schedule(data, body.kind)
            same_schedule = previous and all(
                previous.get(k) == data[k] for k in ("source", "kind", "enabled", *schedule.FIELDS))
            data["next"] = previous.get("next") if same_schedule else following
        if body.enabled and body.kind in listener.events().get(body.source, []) and not any(
            d["enabled"] and (d["source"], d["kind"]) == (body.source, body.kind)
            for d in await st.rows(routing.DUTY)
        ):
            await listener.prepare(body.source, body.kind)
        return await st.edit(routing.DUTY, key, body.rev, data)


@router.post("/grants/{agent_id}", dependencies=WRITE)
async def save_grants(agent_id: plans.Key, body: Grants) -> st.Row:
    known = {t["id"] for f in factories.catalog() for t in f["tools"]}
    if not set(body.tools) <= known:
        raise HTTPException(422, "Неизвестный инструмент")
    tools, docs = list(dict.fromkeys(body.tools)), list(dict.fromkeys(body.documents))
    async with st.atomic():
        await plans.current(agent_id)
        await documents.context(body.documents)
        if body.prefetch is None:
            # A form without the list keeps it; removing a tool also removes its prefetch.
            kept = (await routing.grant(agent_id)).get("prefetch") or []
            prefetch = [item for item in kept if item["tool"] in tools]
        else:
            prefetch = economy.reads([item.model_dump() for item in body.prefetch],
                                     {"tools": tools, "documents": docs})
        data = {"tools": tools, "documents": docs, **({"prefetch": prefetch} if prefetch else {})}
        return await st.edit(routing.GRANT, agent_id, body.rev, data)


@router.post("/events", dependencies=WRITE)
async def receive(body: Incoming) -> st.Row:
    _factory(body.source)
    return _summary(await routing.accept(body.source, body.kind, body.external_id, body.payload))


@router.post("/manual", dependencies=WRITE)
async def manual(body: Manual) -> st.Row:
    agent = await plans.current(body.agent)
    if not agent["active"] or agent["version"] != body.version:
        raise HTTPException(409, "Агент выключен или версия изменилась")
    fixed = {"agent": body.agent, "id": None, "rev": 0, "title": "Поручение владельца", "prompt": body.prompt}
    if body.dry_run:
        fixed["dry_run"] = True
    row = await routing.accept("owner", "manual", body.request_id,
                               {"agent": body.agent, "prompt": body.prompt}, fixed=fixed, priority=body.priority)
    if row.get("dry_run", False) != body.dry_run:
        raise HTTPException(409, "Этот номер запроса уже использован в другом режиме запуска")
    return _summary(row)


@router.get("/events/{key}")
async def event_detail(key: Key) -> st.Row:
    row = await store.require(key)
    return {k: v for k, v in row.items() if k not in {"digest", "pending"}}


@router.post("/events/{key}/retry", dependencies=WRITE)
async def route_again(key: Key) -> st.Row:
    return _summary(await routing.retry(key))


@router.post("/events/{key}/stop", dependencies=WRITE)
async def stop_event(key: Key) -> st.Row:
    async with st.atomic():
        row = await store.require(key)
        if row["state"] not in routing.STOPPABLE:
            raise HTTPException(409, "Этап изменился, обновите журнал")
        saved = await routing.record(row, "cancelled", "control", "Владелец остановил обработку")
    if row["state"] == "running":
        try:
            await studio_broker.job_detail(row["jobs"][-1], cancel=True)
        except HTTPException as exc:
            raise HTTPException(502, "Событие остановлено. Отмену текущего вызова проверьте у Брокера") from exc
    return _summary(saved)
