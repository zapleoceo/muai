"""Типы сводки пульта: поток задач для главной, исполнители и SLA по дням."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel


class HourFlow(BaseModel):
    """Час — начало часа в UTC; `created` и `done` — сколько задач поставлено и закрыто."""
    hour: datetime
    created: int
    done: int


class ActiveTask(BaseModel):
    room: str
    task_id: str
    title: str
    responsible: str | None = None


class Executor(BaseModel):
    """`state`: busy — держит задачу, online — был активен за 15 минут, offline — дольше."""
    agent: str
    session: str | None = None
    online: bool
    assigned: list[ActiveTask]
    state: str
    last_seen_at: datetime | None
    tasks: list[ActiveTask]
    done_7d: int
    registration_reference: str | None = None
    runtime: str | None = None
    machine: str | None = None


class RegisteredExecutor(BaseModel):
    """Один экземпляр, включая неактивные. Не ключ для назначения или доступа."""
    reference: str
    configured_model: str | None = None
    label: str
    principal: str
    account: str | None
    runtime: str | None
    machine: str | None
    status: str
    status_source: str
    last_seen_at: datetime
    ready_until: datetime | None
    claimed_projects: list[str]
    verified_projects: list[str]
    quota_report: str | None


class SlaDay(BaseModel):
    day: datetime
    total: int
    within: int


class Overview(BaseModel):
    generated_at: datetime
    flow: list[HourFlow]
    executors: list[Executor]
    registrations: list[RegisteredExecutor] = []
    sla_days: list[SlaDay]
