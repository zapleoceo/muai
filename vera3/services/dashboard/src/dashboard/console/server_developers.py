"""Студия → Агенты → Разработчик: модели и число карточек серверных разработчиков (docs/server-developers.md)."""
from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.office.executors.broker_config import (
    PROVIDERS,
    BrokerWorker,
    configured_workers,
)
from vera_shared.office.executors.developer_settings import (
    PARALLEL_MAX,
    DeveloperSettings,
    SavedDeveloper,
    SettingsChanged,
    save_developer,
    saved_developers,
)

from dashboard.console import broker_models
from dashboard.console.actions import require_same_origin

log = logging.getLogger(__name__)
_NAMES = {"agent:codex": "Codex", "agent:claude": "Claude"}
_Model = Annotated[str, Field(min_length=1, max_length=128)]


class DeveloperUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    principal: str = Field(min_length=1, max_length=64)
    model: _Model
    models: list[_Model] | None = Field(max_length=100, description="Отмеченные модели; null — все модели подписки.")
    max_parallel: int = Field(ge=1, le=PARALLEL_MAX)
    expected_version: int = Field(ge=0, le=2**53 - 1)


def _workers() -> tuple[BrokerWorker, ...]:
    try:
        return configured_workers()
    except ValueError:
        log.error("OFFICE_BROKER_EXECUTORS is not readable")
        raise HTTPException(503, "Список серверных разработчиков на сервере записан с ошибкой.") from None


async def _offered() -> dict[str, list[str]]:
    """Модели подписок, которые Брокер сейчас отдаёт: провайдер -> имена без приставки."""
    found: dict[str, list[str]] = {provider: [] for provider in PROVIDERS.values()}
    for row in (await broker_models.broker_model_list())["models"]:
        provider, _, name = str(row.get("id") if isinstance(row, dict) else "").partition("/")
        if name and provider in found and row.get("enabled") is True and row.get("offered") is not False:
            found[provider].append(name)
    return {provider: sorted(names) for provider, names in found.items()}


def _row(worker: BrokerWorker, saved: SavedDeveloper | None) -> dict[str, Any]:
    now = saved.settings.over(worker) if saved else worker
    return {"principal": worker.principal, "name": _NAMES[worker.capability],
            "provider": PROVIDERS[worker.capability], "model": now.model,
            "models": None if now.models is None else list(now.models),
            "max_parallel": now.max_parallel, "version": saved.version if saved else 0}


async def developers(response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    workers = _workers()
    saved = await saved_developers()
    try:
        offered: dict[str, list[str]] | None = await _offered() if workers else {}
    except HTTPException:
        offered = None  # Брокер молчит: число карточек всё равно можно поменять
    return {"items": [_row(w, saved.get(w.principal)) for w in workers],
            "offered": offered, "parallel_max": PARALLEL_MAX}


async def save(body: DeveloperUpdate, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    worker = next((w for w in _workers() if w.principal == body.principal), None)
    if worker is None:
        raise HTTPException(404, "Такого разработчика нет на сервере. Обновите страницу.")
    if body.models is not None and body.model not in body.models:
        raise HTTPException(422, "Отметьте модель, которая выбрана основной.")
    before = (await saved_developers()).get(worker.principal)
    known = {worker.model, *((before.settings.model, *(before.settings.models or ())) if before else ())}
    added = {body.model, *(body.models or ())} - known
    if added and added - set((await _offered())[PROVIDERS[worker.capability]]):
        raise HTTPException(422, "Брокер сейчас не отдаёт одну из моделей. Обновите список.")
    try:
        settings = DeveloperSettings(body.model, None if body.models is None else tuple(dict.fromkeys(body.models)),
                                     body.max_parallel)
        saved = await save_developer(worker.principal, settings, body.expected_version)
    except SettingsChanged:
        raise HTTPException(409, "Настройки уже изменились. Обновите их и повторите.") from None
    except ValueError:
        raise HTTPException(422, "Проверьте модели и число карточек.") from None
    log.info("server developer settings saved: %s version %s", worker.principal, saved.version)
    return {"item": _row(worker, saved)}


WRITE = [Depends(require_same_origin)]
