"""Настройки серверных разработчиков из Студии поверх OFFICE_BROKER_EXECUTORS (docs/server-developers.md).

Кто работает и на какой подписке, решает .env. Модель, отмеченные модели и число карточек берутся из базы,
если их там сохранили. Нет записи или она не читается: действует .env."""
from __future__ import annotations

import logging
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


class SettingsChanged(RuntimeError):
    """Настройки уже поменяли после того, как их прочитали."""


@dataclass(frozen=True)
class DeveloperSettings:
    model: str
    #: какие модели можно запускать; None — все модели подписки
    models: tuple[str, ...] | None
    max_parallel: int

    def __post_init__(self) -> None:
        named = (self.model, *(self.models or ()))
        if not all(isinstance(one, str) and MODEL_RE.fullmatch(one) for one in named):
            raise ValueError("model")
        if self.models is not None and self.model not in self.models:
            raise ValueError("default model is not allowed")
        if type(self.max_parallel) is not int or not 1 <= self.max_parallel <= PARALLEL_MAX:
            raise ValueError("max_parallel")

    def over(self, worker: BrokerWorker) -> BrokerWorker:
        return replace(worker, model=self.model, models=self.models, max_parallel=self.max_parallel)


@dataclass(frozen=True)
class SavedDeveloper:
    version: int
    settings: DeveloperSettings


def _read(principal: str, body: dict[str, Any]) -> SavedDeveloper | None:
    try:
        models = body["models"]
        return SavedDeveloper(int(body["version"]), DeveloperSettings(
            body["model"], None if models is None else tuple(models), body["max_parallel"]))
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
            "version": version, "model": settings.model, "max_parallel": settings.max_parallel,
            "models": None if settings.models is None else list(settings.models)})
        await s.commit()
    return SavedDeveloper(version, settings)
