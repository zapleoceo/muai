"""Порт к AIbroker для серверных исполнителей: ёмкость профиля agent-executor, запуск
прогона в изолированном рабочем каталоге проекта, события прогона и отмена.

Контракт — `/v1/agent/runs` брокера с `profile=agent-executor` (у прогона есть журнал
событий; `/v1/jobs` — чатовый контракт без событий). Реализации: `HttpBrokerJobs`
(broker_http.py) и фейк в тестах."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

PROFILE = "agent-executor"
MAX_CONFLICTS = 4  # oldest plus the three most recent, in the private run record only
TERMINAL_EVENTS = frozenset({"run.completed", "run.failed", "run.cancelled", "run.timed_out"})

RefusalCode = Literal["busy", "quota", "not_allowed", "no_repo", "disabled", "unavailable",
                      "bad_request", "git_failed", "timeout"]


class BrokerRefused(RuntimeError):
    """Брокер не принял прогон; `code` — короткая причина без текста ответа.
    retry_after_s — срок из Retry-After, если брокер его назвал.
    no_run — прогона с этим ключом у брокера точно нет."""

    def __init__(self, code: RefusalCode, retry_after_s: int | None = None, *,
                 no_run: bool = False, key_conflict: bool = False) -> None:
        super().__init__(code)
        self.code, self.retry_after_s, self.no_run = code, retry_after_s, no_run
        self.key_conflict = key_conflict


@dataclass(frozen=True)
class BrokerQuotaWindow:
    """Окно лимита учётки брокера; времена — ISO 8601 в UTC."""
    window: Literal["5h", "week"]
    percent_used: float
    resets_at: str
    measured_at: str


@dataclass(frozen=True)
class BrokerAbsentWindow:
    """Провайдер подтвердил, что такого окна у подписки нет. Это не «не измерено»."""
    window: Literal["5h", "week"]
    measured_at: str


@dataclass(frozen=True)
class BrokerAccount:
    """Учётка брокера из capacity: короткое имя (owner, claude-2), не email."""
    account_id: str
    plan: str | None = None
    quota_windows: tuple[BrokerQuotaWindow, ...] = ()
    #: почему окон нет (QUOTA_UNKNOWN); None — окна есть или брокер причину не назвал
    quota_unknown: str | None = None
    #: окна, которых у подписки нет по прямому ответу провайдера
    absent_windows: tuple[BrokerAbsentWindow, ...] = ()
    #: одинаков у всех имён одной подписки, не раскрывает её; None — брокер её не опознал
    fingerprint: str | None = None


@dataclass(frozen=True)
class BrokerCapacity:
    capability: str
    enabled: bool
    slots: int
    in_flight: int
    waiting_quota: int
    free: int
    projects: frozenset[str]
    #: None — брокер поля не прислал (старая версия), прислал null или неверный вид
    account: BrokerAccount | None = None
    # Explicit Broker evidence: scoped developer tools/workspace, fresh Go limit, owner's word on the balance.
    # Older or unconfigured Brokers never set it; ordinary OpenCode remains independent.
    opencode_developer_ready: bool = False


@dataclass(frozen=True)
class BrokerRunRequest:
    capability: str
    account_id: str
    project_key: str
    task_id: str
    prompt: str
    idempotency_key: str
    wall_timeout_s: int = 10_800
    idle_timeout_s: int = 10_800
    model: str | None = None
    publish_message: str | None = None
    #: продолжить ветку прежнего прогона ровно с этого коммита; старый брокер поля не читает
    base_branch: str | None = None
    base_sha: str | None = None
    #: продолжить сессию прежнего прогона той же учётки (session.assigned)
    session_id: str | None = None
    #: глубина размышления; None — как решит сама модель
    effort: str | None = None
    # Private recovery data in the existing run store only. Never part of the HTTP request.
    conflicts: list[dict[str, Any]] = field(default_factory=list, repr=False, compare=False)
    answer_versions: dict[str, int] = field(default_factory=dict, repr=False, compare=False)
    # The original PR target survives a restart even though agent-git now checks out the saved branch.
    checkpoint_target: str | None = None
    checkpoint_origin: str | None = None


@dataclass(frozen=True)
class BrokerEvent:
    seq: int
    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    at: datetime | None = None  # наивный UTC, время события у брокера


@dataclass(frozen=True)
class BrokerEvents:
    events: tuple[BrokerEvent, ...]
    next_after_seq: int
    finished: bool


@dataclass(frozen=True)
class WorkspaceCheck:
    """Что брокер увидел в каталоге проекта после обновления; nonce выдал Office."""
    project_key: str
    repo: str
    branch: str
    local_head: str
    remote_head: str
    nonce: str


@runtime_checkable
class BrokerJobs(Protocol):
    async def capacity(self, capability: str) -> BrokerCapacity: ...

    async def models(self) -> tuple[str, ...]: ...

    async def submit(self, req: BrokerRunRequest) -> int: ...

    async def events(self, run_id: int, after_seq: int) -> BrokerEvents: ...

    async def cancel(self, run_id: int) -> None: ...

    async def workspace_check(self, capability: str, project_key: str,
                              nonce: str) -> WorkspaceCheck: ...  # noqa: F841 — параметр протокола, проверяется реализацией
