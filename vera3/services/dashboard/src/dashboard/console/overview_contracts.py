"""Типы сводки пульта: поток задач для главной, исполнители и SLA по дням."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer


class HourFlow(BaseModel):
    """Час — начало часа в UTC; `created` и `done` — сколько задач поставлено и закрыто."""
    hour: datetime
    created: int
    done: int


class TaskBrief(BaseModel):
    room: str
    task_id: str
    label: str
    lease_until: datetime


class ActiveTask(BaseModel):
    room: str
    task_id: str
    title: str
    responsible: str | None = None
    held: bool = False  # карточка сейчас у кого-то на руках
    last_progress_at: datetime | None = None
    brief: TaskBrief | None = None


class Executor(BaseModel):
    """`state`: busy — ведёт задачу, online — был активен за 15 минут, offline — дольше.

    `reserved` — карточки, выданные вместе с другими, начало которых ничем не подтверждено: они у исполнителя,
    но в работе не считаются. Без них поля в ответе нет.
    `name` — модель, место и имя, которое исполнитель передал при входе в Офис."""
    agent: str
    session: str | None = None
    name: str | None = None
    online: bool
    confirmed: bool = False
    assigned: list[ActiveTask]
    state: str
    last_seen_at: datetime | None
    tasks: list[ActiveTask]
    done_7d: int
    registration_reference: str | None = None
    runtime: str | None = None
    machine: str | None = None
    reserved: list[ActiveTask] = []

    @model_serializer(mode="wrap")
    def _without_empty_reserve(self, dump: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = dump(self)
        if not data.get("reserved"):
            data.pop("reserved", None)
        return data


class LimitView(BaseModel):
    """Окно лимита по самоотчёту сессии (get_usage); не измерение Офиса."""
    window: str
    percent_used: float | None = None
    resets_at: datetime | None = None
    measured_at: datetime | None = None


class PassportView(BaseModel):
    """Паспорт v3: всё заявлено сессией. account_label — email аккаунта провайдера.

    account_key — ключ группы на столе: провайдер + email. Один email у двух провайдеров
    (Anthropic и OpenAI) — два разных аккаунта с разными лимитами."""
    account_key: str | None = None
    account_label: str | None = None
    account_provider: str | None = None
    #: имя учётки AIbroker у серверного исполнителя (owner, claude-2); не email
    broker_account: str | None = None
    plan: str | None = None
    declared_model: str | None = None
    model_effort: str | None = None
    hardware: dict[str, str] = {}
    limits: list[LimitView] | None = None
    limits_source: str | None = None
    limits_measured_at: datetime | None = None


class TimelinePoint(BaseModel):
    at: datetime
    kind: str
    label: str
    room: str | None
    task_id: str | None
    title: str


class RegisteredExecutor(BaseModel):
    """Один экземпляр, включая неактивные. Не ключ для назначения или доступа."""
    reference: str
    alive: bool = False
    recovery_bound: bool = False  # есть ключ самовосстановления; сам ключ и его хеш не отдаются
    activity: list[TimelinePoint] = []
    presence: str = "offline"  # working | free | offline | unknown, см. vera_shared.office.pm_presence.presence
    presence_until: datetime | None = None
    configured_model: str | None = None
    label: str
    raw_label: str | None = None  # подпись без модели и места: по ней узнают тестовые записи
    session_name: str | None = None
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
    passport: PassportView = PassportView()
    on_desk: bool = Field(True, exclude=True)  # False: строка нужна только замерами лимитов общего аккаунта


class SessionModel(BaseModel):
    """Модель сессии, которой на столе уже нет: по ней журнал и Гант выбирают портрет."""
    principal: str
    session_name: str
    model: str


class SlaDay(BaseModel):
    day: datetime
    claimed: int = 0
    total: int
    within: int


class RoleActivity(BaseModel):
    """`model` — модель, которую провайдер назвал в последней квитанции роли."""
    role: str
    label: str
    model: str | None = None
    activity: list[TimelinePoint] = []


class Overview(BaseModel):
    models: list[SessionModel] = []  # только в чтении стола
    role_activity: list[RoleActivity] = []
    generated_at: datetime
    flow: list[HourFlow]
    executors: list[Executor]
    registrations: list[RegisteredExecutor] = []
    sla_days: list[SlaDay]
