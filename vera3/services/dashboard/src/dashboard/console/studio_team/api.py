"""Private JSON API for the Studio team: policies, plans, runs and approvals."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import Field
from vera_shared import control
from vera_shared.room import office_rules

from dashboard.console import session, studio_broker
from dashboard.console.actions import require_same_origin
from dashboard.console.department import plan_runs
from dashboard.console.finance.budget_agent import BudgetAgent
from dashboard.console.studio_team import catalog, engine, plans, scheduler, sources
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/console/api/studio", dependencies=[Depends(session.require_console)])
WRITE = [Depends(require_same_origin)]
PlanID = Annotated[str, Path(pattern=r"^[a-z0-9_-]{2,64}$")]


class Toggle(plans.Form):
    paused: bool


class Launch(plans.Form):
    request_id: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    rev: int = Field(ge=1)


class Decision(plans.Form):
    index: int = Field(ge=0)
    action: Literal["continue", "stop"]


class Revision(plans.Form):
    rev: int = Field(ge=1)


async def directory() -> st.Row:
    """Common directory without retrieving Broker attempts, prompts or workflow histories."""
    agents = await plans.roster()
    profiles = [{**a, "policy": await st.policy(k)} for k, a in agents.items()]
    flows = [p for p in await st.rows("plan") if not p.get("archived")]
    used, launched = await st.studio_usage()
    duties = await st.rows("dep_duty")
    used.update(d["agent"] for d in duties)
    grants = await st.rows("dep_grant")
    used.update(g["id"] for g in grants)
    return {"agents": profiles, "plans": flows, "duties": duties, "grants": grants,
            "templates": catalog.templates(profiles, flows, used, launched)}


@router.get("/team")
async def team() -> st.Row:
    data = await directory()
    scheduled = [d for d in data["duties"] if d["source"] == "schedule"]
    receipts = await st.scheduled_duty_runs([d["id"] for d in scheduled])
    return {
        "local_agents": [BudgetAgent.profile()],
        "agents": [{**a, "used": await st.used_today(a["agent_def_id"])} for a in data["agents"]],
        "schedules": [{**{k: v for k, v in d.items() if k != "prompt"}, "last_run": receipts.get(d["id"])}
                      for d in scheduled],
        "duty_rules": [
            {k: d[k] for k in ("id", "title", "agent", "enabled") if k in d}
            | {"audience": d.get("audience", "shared")}
            for d in data["duties"] if d["source"] != "schedule"
        ],
        "office_rules": {"version": office_rules.VERSION, "text": office_rules.TEXT},
        "plans": data["plans"],
        "templates": data["templates"],
        "runs": await st.recent_runs(),
        "attempts": [{k: v for k, v in row.items() if k != "digest"}
                     for row in await st.rows("attempt", 150)],
        "now": st.clock(),
        "scheduler_enabled": scheduler.schedule_enabled(),
    }


@router.post("/policy/{agent_id}", dependencies=WRITE)
async def policy(agent_id: plans.Key, body: plans.Policy) -> st.Row:
    return await plans.save_policy(agent_id, body, await plans.roster())


@router.get("/preview/{agent_id}")
async def preview(agent_id: plans.Key) -> dict[str, Any]:
    await plans.current(agent_id)
    return await sources.collect((await st.policy(agent_id))["sources"])


@router.post("/plans/{key}", dependencies=WRITE)
async def save_plan(key: PlanID, body: plans.Plan) -> st.Row:
    return await plans.save(key, body, await plans.roster())


@router.post("/plans/{key}/run", dependencies=WRITE)
async def start(key: PlanID, body: Launch) -> st.Row:
    agents = await plans.roster()
    async with st.atomic():
        plan = await st.require("plan", key)
        if plan["rev"] != body.rev or plan.get("archived"):
            raise HTTPException(409, "Процесс изменился")
        await plans.validate(plan, agents)
        request_id = str(UUID(body.request_id))
        if (old := await st.find("run", request_id)) and old["plan"] != key:
            raise HTTPException(409, "Повторный номер запуска")
        if not old and plan["trigger"] != "manual" and await st.plan_busy(key):
            raise HTTPException(409, "Предыдущий запуск процесса ещё не завершён")
        return await engine.enqueue(plan, request_id, "manual")


@router.post("/plans/{key}/{action}", dependencies=WRITE)
async def plan_action(key: PlanID, action: Literal["pause", "archive"], body: Revision) -> st.Row:
    async with st.atomic():
        plan = await st.require("plan", key)
        return await st.edit("plan", key, body.rev, {
            **plan, "archived": action == "archive", "next": None, "enabled": False})


@router.get("/runs/{key}")
async def run_detail(key: PlanID) -> st.Row:
    row = await st.require("run", key)
    return {**row, "answer": await plan_runs.answer(row)} if row.get("department") else row


@router.post("/runs/{key}", dependencies=WRITE)
async def decision(key: PlanID, body: Decision) -> st.Row:
    async with st.atomic():
        row = await st.require("run", key)
        if body.index != row["index"] or row["state"] not in ("review", "queued", "running"):
            raise HTTPException(409, "Статус изменился. Обновите журнал")
        if body.action == "continue":
            if row["state"] != "review" or row["plan"] == "architect-review":
                raise HTTPException(409, "Этот запуск не ждёт подтверждения")
            return await engine.change(row, "queued", "Владелец подтвердил передачу",
                                       index=row["index"] + 1)
        job = row["jobs"][-1] if row["state"] == "running" and row["jobs"] else None
        if row.get("department") and row["state"] != "review":
            job = await plan_runs.stop(row, "Владелец остановил процесс")
        result = await engine.change(row, "cancelled", "Владелец остановил процесс")
    if job:
        try:
            await studio_broker.job_detail(job, cancel=True)
        except HTTPException as exc:
            raise HTTPException(
                502, "Цепочка остановлена. Отмену текущего запроса проверьте у Брокера") from exc
    return result


@router.post("/backfill", dependencies=WRITE)
async def backfill(body: Toggle) -> dict[str, bool]:
    await control.set_backfill_paused(body.paused)
    return {"paused": body.paused}


router.add_api_route("/hub", sources.hub, methods=["GET"])
router.add_api_route("/runtime", sources.runtime, methods=["GET"])
