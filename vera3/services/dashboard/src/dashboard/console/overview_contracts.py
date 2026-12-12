"""Типы сводки пульта: агрегаты для графиков главного экрана, исполнителей и SLA."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel


class HourFlow(BaseModel):
    """Час — начало часа в UTC; `created` и `done` — сколько задач поставлено и закрыто."""
    hour: datetime
    created: int
    done: int


class ProjectLoad(BaseModel):
    project: str
    open: int


class ActiveTask(BaseModel):
    room: str
    task_id: str
    title: str


class Executor(BaseModel):
    """`state`: busy — держит задачу, online — был активен за 15 минут, offline — дольше."""
    agent: str
    state: str
    last_seen_at: datetime | None
    tasks: list[ActiveTask]
    done_7d: int
    activity: list[int]


class SlaDay(BaseModel):
    day: datetime
    total: int
    within: int


class Overview(BaseModel):
    generated_at: datetime
    flow: list[HourFlow]
    projects: list[ProjectLoad]
    executors: list[Executor]
    sla_days: list[SlaDay]
