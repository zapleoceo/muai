"""Настройки серверных разработчиков из Студии поверх OFFICE_BROKER_EXECUTORS (docs/server-developers.md).

Кто работает и на какой подписке, решает .env. Модели, проекты, время и число карточек берутся из базы,
если их там сохранили. Нет записи или она не читается: действует .env."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import select

from vera_shared.db import studio_items
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.office.executors.broker_config import MODEL_RE, BrokerWorker, configured_workers

log = logging.getLogger(__name__)
KIND = "server_developer"
#: столько вмещает реестр исполнителей: CHECK (max_parallel BETWEEN 1 AND 16)
PARALLEL_MAX = 16
#: что принимает Брокер в /v1/agent/runs, в секундах
WALL_RANGE = (10, 10_800)
IDLE_RANGE = (5, 10_800)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
_PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


class SettingsChanged(RuntimeError):
    """Настройки уже поменяли после того, как их прочитали."""


@dataclass(frozen=True)
class DeveloperSettings:
    model: str
    #: какие модели можно запускать; None — все модели подписки
    models: tuple[str, ...] | None
    max_parallel: int
    #: ключи доступа проектов; None — все проекты исполнителей
    projects: tuple[str, ...] | None = None
    wall_timeout_s: int = 10_800
    idle_timeout_s: int = 10_800
    #: глубина размышления; None — как решит сама модель
    effort: str | None = None

    def __post_init__(self) -> None:
        named = (self.model, *(self.models or ()))
        if not all(isinstance(one, str) and MODEL_RE.fullmatch(one) for one in named):
            raise ValueError("model")
        if self.models is not None and self.model not in self.models:
            raise ValueError("default model is not allowed")
        if type(self.max_parallel) is not int or not 1 <= self.max_parallel <= PARALLEL_MAX:
            raise ValueError("max_parallel")
        if self.projects is not None and not (
                self.projects and all(isinstance(p, str) and _PROJECT_RE.fullmatch(p) for p in self.projects)):
            raise ValueError("projects")
        for value, (low, high) in ((self.wall_timeout_s, WALL_RANGE), (self.idle_timeout_s, IDLE_RANGE)):
            if type(value) is not int or not low <= value <= high:
                raise ValueError("timeout")
        if self.effort is not None and self.effort not in EFFORTS:
            raise ValueError("effort")

    def over(self, worker: BrokerWorker) -> BrokerWorker:
        if worker.capability == "agent:opencode":
            # Studio may narrow projects/timeouts, but cannot change the owner-defined pin or slot cap.
            return replace(worker, projects=None if self.projects is None else frozenset(self.projects),
                           wall_timeout_s=self.wall_timeout_s, idle_timeout_s=self.idle_timeout_s)
        return replace(worker, model=self.model, models=self.models, max_parallel=self.max_parallel,
                       projects=None if self.projects is None else frozenset(self.projects),
                       wall_timeout_s=self.wall_timeout_s, idle_timeout_s=self.idle_timeout_s,
                       effort=self.effort)


@dataclass(frozen=True)
class SavedDeveloper:
    version: int
    settings: DeveloperSettings


def _read(principal: str, body: dict[str, Any]) -> SavedDeveloper | None:
    try:
        named = {key: None if body.get(key) is None else tuple(body[key]) for key in ("models", "projects")}
        times = {key: body[key] for key in ("wall_timeout_s", "idle_timeout_s", "effort") if key in body}
        return SavedDeveloper(int(body["version"]), DeveloperSettings(
            model=body["model"], max_parallel=body["max_parallel"], **named, **times))
    except (KeyError, TypeError, ValueError) as exc:
        log.error("%s: saved developer settings are not readable (%s), .env applies", principal, type(exc).__name__)
        return None


async def saved_developers() -> dict[str, SavedDeveloper]:
    async with get_session() as s:
        rows = (await s.execute(select(Item.id, Item.body).where(Item.kind == KIND))).all()
    return {key: found for key, body in rows if (found := _read(key, body)) is not None}


async def current_workers() -> tuple[BrokerWorker, ...]:
    """Исполнители из .env с настройками из Студии. Цикл читает их на каждом такте."""
    workers = configured_workers()
    if not workers:
        return workers
    saved = await saved_developers()
    return tuple(saved[w.principal].settings.over(w) if w.principal in saved else w for w in workers)


async def save_developer(principal: str, settings: DeveloperSettings, expected_version: int) -> SavedDeveloper:
    async with get_session() as s:
        body = await studio_items.get_body(s, KIND, principal, lock=True)
        if (body["version"] if body else 0) != expected_version:
            raise SettingsChanged(principal)
        version = expected_version + 1
        await studio_items.upsert(s, KIND, principal, {
            key: list(value) if isinstance(value, tuple) else value
            for key, value in {**vars(settings), "version": version}.items()})
        await s.commit()
    return SavedDeveloper(version, settings)
