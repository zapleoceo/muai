"""Owner-managed department, delegation edges and local civil-time schedules."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from vera_shared.office.agents import builder

from dashboard.console.studio_team import schedule, sources
from dashboard.console.studio_team import state as st
from dashboard.console.studio_team.schedule import next_time as next_time

Name = Annotated[str, StringConstraints(min_length=1, max_length=80, strip_whitespace=True)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]


class Form(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Policy(Form):
    rev: int = Field(ge=0)
    role: Name
    department: Name
    lead: Key | None = None
    sources: list[str] = Field(max_length=7)
    peers: list[Key] = Field(max_length=24)
    limit: int | None = Field(default=None, ge=1, le=100)
    rules: str = Field(max_length=3000)


class Step(Form):
    agent: Key
    prompt: str = Field(min_length=1, max_length=5000)
    review: bool = True
    read_only: bool = False
    models: list[Annotated[str, StringConstraints(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=8
    )


class ScheduleFields(Form):
    time: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    weekday: int | None = Field(default=None, ge=0, le=6)
    tz: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = None
    interval_minutes: int | None = Field(default=None, ge=1)
    cron: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)] | None = None


class Plan(ScheduleFields):
    rev: int = Field(ge=0)
    title: Name
    steps: list[Step] = Field(min_length=1, max_length=8)
    trigger: Literal["manual", "daily", "workdays", "weekly", "hourly", "interval", "cron"]
    enabled: bool
    priority: Literal["interactive", "batch"] = "batch"


async def roster() -> dict[str, st.Row]:
    return {a["agent_def_id"]: a for a in await builder.list_agent_defs("vera")}


async def current(key: str) -> st.Row:
    try:
        agent = await builder.get_agent_view(key)
    except builder.AgentNotFound as exc:
        raise HTTPException(404, "Агент не найден") from exc
    if agent["app"] != "vera":
        raise HTTPException(404, "Агент Веры не найден")
    return agent


async def save_policy(key: str, form: Policy, agents: dict[str, st.Row]) -> st.Row:
    if key not in agents or not set(form.peers) <= agents.keys() or key in form.peers:
        raise HTTPException(422, "Проверьте список получателей")
    if not set(form.sources) <= sources.READERS.keys() or len(form.sources) != len(set(form.sources)):
        raise HTTPException(422, "Нельзя подключить этот источник")
    async with st.atomic():
        seen = {key}
        parent = form.lead
        while parent:
            if parent in seen or parent not in agents:
                raise HTTPException(422, "Проверьте цепочку руководителей. Циклы запрещены")
            seen.add(parent)
            parent = (await st.policy(parent))["lead"]
        return await st.edit("policy", key, form.rev, form.model_dump())


def prepare_schedule(data: st.Row, trigger: str | None = None) -> str | None:
    rule = {**data, "trigger": trigger} if trigger else data
    try:
        following = schedule.prepare(rule)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    data["cron"] = rule.get("cron")
    return following


async def validate(plan: st.Row, agents: dict[str, st.Row], *, pin: bool = False) -> None:
    seen: set[str] = set()
    previous = None
    for step in plan["steps"]:
        key = step["agent"]
        if key in seen or key not in agents or not step["prompt"].strip():
            raise HTTPException(422, "Нужны разные сотрудники и текст каждого этапа")
        if previous and key not in (await st.policy(previous))["peers"]:
            raise HTTPException(
                422, f"{agents[previous]['name']} не может передать результат агенту {agents[key]['name']}")
        agent = agents[key]
        if not agent["active"] and (not pin or plan["enabled"]):
            raise HTTPException(409, f"Включите агента «{agent['name']}»")
        version = agent["version"]
        rev = (await st.policy(key))["rev"]
        if pin:
            step.update(version=version, policy=rev)
        elif step.get("version") != version or step.get("policy") != rev:
            raise HTTPException(409, "Изменились агент или права. Проверьте и пересохраните процесс")
        seen.add(key)
        previous = key


async def save(key: str, form: Plan, agents: dict[str, st.Row]) -> st.Row:
    data = form.model_dump()
    if key == "architect-review" and (len(form.steps) != 1 or not form.steps[0].read_only):
        raise HTTPException(422, "Архитектурный обзор требует один этап только для чтения")
    if data["trigger"] == "manual":
        data["enabled"] = False
    async with st.atomic():
        await validate(data, agents, pin=True)
        data["next"] = prepare_schedule(data)
        return await st.edit("plan", key, form.rev, data)
