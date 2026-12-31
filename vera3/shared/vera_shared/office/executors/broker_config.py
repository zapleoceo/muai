"""OFFICE_BROKER_EXECUTORS — какие воркеры брокера становятся исполнителями Офиса.

Формат: `broker-claude=claude:<model>@<account>[/<max_parallel>]`, записи через запятую.
Модель обязательна и точная (как в политике проекта брокера, без `claude-sub/`): прогон без
модели брокер отвергает 403 на каждой карточке, поэтому запись без неё — ошибка при старте.
Принципал обязан начинаться с `broker-`: так он не совпадает ни с одним человеческим или
клиентским принципалом (`claude`, `codex`), и у него свои tier, допуски и отзыв. Пусто —
ни одного исполнителя: ничего не регистрируется. Флаг читается на каждом такте, поэтому
удаление записи отзывает исполнителя без рестарта.

OFFICE_BROKER_PROJECT_ACCESS — чем accept проверяет доступ к проекту: `none` (по
умолчанию, NoVerifiedAccess) или `attested` (PgProjectAccess из PR проверяющего,
грузится лениво; нет модуля — отказ при старте). Читается один раз при старте цикла."""
from __future__ import annotations

import importlib
import os
import re
from dataclasses import dataclass, field
from typing import Literal

from vera_shared import flags
from vera_shared.office.agent_names import model_title
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry.directory import NoVerifiedAccess

ENV = "OFFICE_BROKER_EXECUTORS"
MAX_PARALLEL_CAP = 16
CODEX_MAX_PARALLEL_CAP = 16
KIMI_PRINCIPAL = "broker-opencode-kimi"
KIMI_MODEL = "kimi-k3.1-pro"
KIMI_ACCOUNT = "owner"
#: точное имя модели без `claude-sub/`, как в политике проекта брокера
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_ENTRY_RE = re.compile(r"^(broker-[a-z0-9_-]{1,57})=(claude|codex|opencode)"
                       r":([A-Za-z0-9][A-Za-z0-9_.-]{0,127})@"
                       r"([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})(?:/([1-9][0-9]?))?$")

BrokerCapability = Literal["agent:claude", "agent:codex", "agent:opencode"]
#: чем платит исполнитель: так же Брокер называет провайдера подписочных заданий
PROVIDERS: dict[str, str] = {"agent:claude": "claude-sub", "agent:codex": "codex-sub",
                            "agent:opencode": "opencode-sub"}
ACCESS_ENV = "OFFICE_BROKER_PROJECT_ACCESS"
ACCESS_MODULE = "vera_shared.office.registry.pg_project_access"
ACCESS_CLASS = "PgProjectAccess"
#: допуски и результаты проверяющего имеют область room + project; оферы брокеру — из main
ACCESS_ROOM = "main"
#: место в имени и паспорте; в office_hello остаётся machine=server
HOST_NAME = "Hetzner"


@dataclass(frozen=True)
class BrokerWorker:
    principal: str
    capability: BrokerCapability
    account_id: str
    model: str
    max_parallel: int = 1
    #: модели, отмеченные в Студии (developer_settings.py); None — все модели подписки
    models: tuple[str, ...] | None = None
    #: модель → сколько её прогонов идёт сразу; модель без записи держит только общий предел
    model_limits: dict[str, int] = field(default_factory=dict, hash=False)
    wall_timeout_s: int = 10_800

    def __post_init__(self) -> None:
        if self.capability == "agent:opencode" and (
                self.principal != KIMI_PRINCIPAL or self.model != KIMI_MODEL
                or self.account_id != KIMI_ACCOUNT or self.max_parallel != 1
                or self.models not in (None, (KIMI_MODEL,))):
            raise ValueError("Kimi developer requires its single pinned owner worker")
        if self.principal == KIMI_PRINCIPAL and self.capability != "agent:opencode":
            raise ValueError("Kimi developer principal is reserved")

    def may_run(self, model: str) -> bool:
        if self.capability == "agent:opencode":
            return model == KIMI_MODEL
        return self.models is None or model in self.models

    @property
    def tight_limits(self) -> dict[str, int]:
        """Пределы ниже общего. Остальные ничего не меняют: раньше сработает общий."""
        return {model: limit for model, limit in self.model_limits.items() if limit < self.max_parallel}

    @property
    def runtime(self) -> str:
        return f"aibroker-{self.capability.removeprefix('agent:')}"

    @property
    def display_name(self) -> str:
        """Подпись для людей: модель и место. Права и допуски по-прежнему у principal."""
        return f"{model_title(self.model)} · {HOST_NAME}"


def parse_workers(raw: str | None) -> tuple[BrokerWorker, ...]:
    workers: dict[str, BrokerWorker] = {}
    for entry in (raw or "").split(","):
        if not entry.strip():
            continue
        m = _ENTRY_RE.match(entry.strip())
        if m is None:
            raise ValueError(f"{ENV} entries look like broker-claude=claude:<model>@<account>[/n] "
                             f"and the model is required; check {entry.partition('=')[0].strip()[:64]!r}")
        principal, kind, model, account, parallel = m.groups()
        if principal in workers:
            raise ValueError(f"{ENV} lists {principal} twice")
        capability: BrokerCapability = {"claude": "agent:claude", "codex": "agent:codex",
                                        "opencode": "agent:opencode"}[kind]  # type: ignore[assignment]
        if capability == "agent:opencode" and int(parallel or 1) != 1:
            raise ValueError("Kimi developer has exactly one slot")
        cap = CODEX_MAX_PARALLEL_CAP if capability == "agent:codex" else MAX_PARALLEL_CAP
        workers[principal] = BrokerWorker(principal, capability, account, model, min(int(parallel or 1), cap))
    return tuple(workers.values())


def configured_workers() -> tuple[BrokerWorker, ...]:
    return parse_workers(os.environ.get(ENV))


def configured_access() -> ProjectAccess:
    if flags.mode(ACCESS_ENV) == "none":
        return NoVerifiedAccess()
    try:
        access_cls = getattr(importlib.import_module(ACCESS_MODULE), ACCESS_CLASS)
    except (ImportError, AttributeError) as exc:
        raise RuntimeError(f"{ACCESS_ENV}=attested needs {ACCESS_MODULE}.{ACCESS_CLASS}, "
                           "which this build does not have") from exc
    return access_cls(ACCESS_ROOM)
