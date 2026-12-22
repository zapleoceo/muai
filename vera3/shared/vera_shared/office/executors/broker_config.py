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
from dataclasses import dataclass
from typing import Literal

from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry.directory import NoVerifiedAccess

ENV = "OFFICE_BROKER_EXECUTORS"
MAX_PARALLEL_CAP = 4
_ENTRY_RE = re.compile(r"^(broker-[a-z0-9_-]{1,57})=(claude|codex)"
                       r":([A-Za-z0-9][A-Za-z0-9_.-]{0,127})@"
                       r"([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})(?:/([1-9]))?$")

BrokerCapability = Literal["agent:claude", "agent:codex"]
AccessMode = Literal["none", "attested"]
ACCESS_ENV = "OFFICE_BROKER_PROJECT_ACCESS"
ACCESS_MODULE = "vera_shared.office.registry.pg_project_access"
ACCESS_CLASS = "PgProjectAccess"
#: допуски и результаты проверяющего имеют область room + project; оферы брокеру — из main
ACCESS_ROOM = "main"


HOST_NAME = "Hetzner"


def model_title(model: str) -> str:
    """gpt-6.1-sol -> GPT-6.1 Sol, claude-opus-5-6 -> Claude Opus 5.6; иначе имя как есть."""
    head, *rest = [part for part in model.split("-") if part] or [model]
    if head == "gpt" and rest:
        return " ".join([f"GPT-{rest[0]}", *(part.capitalize() for part in rest[1:])])
    if head == "claude" and rest:
        words = [part.capitalize() for part in rest if not part[0].isdigit()]
        version = ".".join(part for part in rest if part[0].isdigit())
        return " ".join(["Claude", *words, *([version] if version else [])])
    return model


@dataclass(frozen=True)
class BrokerWorker:
    principal: str
    capability: BrokerCapability
    account_id: str
    model: str
    max_parallel: int = 1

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
        capability: BrokerCapability = "agent:claude" if kind == "claude" else "agent:codex"
        workers[principal] = BrokerWorker(principal, capability, account, model,
                                          min(int(parallel or 1), MAX_PARALLEL_CAP))
    return tuple(workers.values())


def configured_workers() -> tuple[BrokerWorker, ...]:
    return parse_workers(os.environ.get(ENV))


def parse_access_mode(raw: str | None) -> AccessMode:
    mode = (raw or "").strip().lower() or "none"
    if mode not in ("none", "attested"):
        raise ValueError(f"{ACCESS_ENV} is none or attested, got {raw!r}")
    return "attested" if mode == "attested" else "none"


def configured_access() -> ProjectAccess:
    if parse_access_mode(os.environ.get(ACCESS_ENV)) == "none":
        return NoVerifiedAccess()
    try:
        access_cls = getattr(importlib.import_module(ACCESS_MODULE), ACCESS_CLASS)
    except (ImportError, AttributeError) as exc:
        raise RuntimeError(f"{ACCESS_ENV}=attested needs {ACCESS_MODULE}.{ACCESS_CLASS}, "
                           "which this build does not have") from exc
    return access_cls(ACCESS_ROOM)
