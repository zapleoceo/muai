"""Типы экрана «Агенты»: карточка Сервер-диспетчера, группы по аккаунтам, счётчики. Только чтение."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.office.registry.passport import RuntimeSettings

from dashboard.console.overview_contracts import TaskBrief

DispatcherMode = Literal["live", "paused"]


class AgentError(BaseModel):
    """Одна неудачная попытка шага очереди; текста ответа провайдера здесь нет."""
    item_id: int
    at: datetime
    queue: str | None = None
    provider: str | None = None
    model: str | None = None
    error_kind: str | None = None


class DispatcherCard(BaseModel):
    """Паспорт действующего диспетчера, данные очереди и история последнего решения."""
    name: str | None = None
    mode: str = "unknown"
    requested_mode: str | None = None
    owner_control_available: bool = False
    host: str | None = None
    room_status: str | None = None
    runtime_error: str | None = None
    shadow_at: datetime | None = None
    last_result_at: datetime | None = None
    queue_name: str | None = None
    model_at: datetime | None = None
    alive: bool | None = None
    pulse_at: datetime | None = None
    pulse_source: str = "none"
    model: str | None = None
    model_served: str | None = None
    queue: int = 0
    window_h: int = 24
    total: int = 0
    within: int = 0
    share_pct: float | None = None
    p50_s: float | None = None
    p90_s: float | None = None
    target_s: int = DECISION_SLA_MS // 1000
    misses: dict[str, int] = {}
    errors: list[AgentError] = []
    available: bool = True


class LimitBar(BaseModel):
    window: str
    percent_used: float | None = None
    resets_at: datetime | None = None
    measured_at: datetime | None = None
    mismatch: bool = False


class AgentSession(BaseModel):
    reference: str
    label: str
    session_name: str | None = None
    machine: str | None = None
    runtime: str | None = None
    model: str | None = None
    effort: str | None = None
    status: str
    alive: bool
    active_until: datetime | None = None
    next_sync_at: datetime | None = None
    reported_at: datetime | None = None
    runtime_settings: RuntimeSettings | None = None
    stale: bool = True
    cards_in_work: int = 0
    current_task: TaskBrief | None = None
    subagents: int = 0
    passport_complete: bool = False
    passport_missing: list[str] = []


class AccountGroup(BaseModel):
    """key=None — сессии без подтверждённого аккаунта."""
    key: str | None = None
    label: str | None = None
    provider: str | None = None
    #: имя учётки AIbroker у группы серверных исполнителей; label (email) у неё пуст
    broker_account: str | None = None
    plan: str | None = None
    limits_source: str | None = None
    windows: list[LimitBar] = []
    sessions: list[AgentSession] = []


class AgentCounters(BaseModel):
    total: int = 0
    alive: int = 0
    busy: int = 0
    unassigned_cards: int = 0
    archived: int = 0  # скрытые из списка архивные регистрации; история остаётся


class ManagedAgent(BaseModel):
    """Configured service bindings, separate from reported executor sessions."""

    id: str
    name: str
    description: str
    queue_name: str
    hub_name: str | None = None
    enabled: bool | None = None
    status: str = "unknown"


class AgentsScreen(BaseModel):
    generated_at: datetime
    pulse_ttl_s: int
    pulse_interval_s: int
    stale_after_s: int
    counters: AgentCounters
    dispatcher: DispatcherCard
    accounts: list[AccountGroup]
    managed: list[ManagedAgent] = []
