"""Студия → Агенты → Разработчик: настройки серверных разработчиков (docs/server-developers.md)."""
from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.db.engine import get_session
from vera_shared.inbox.policy import load_policy
from vera_shared.llm.agent_registry import get_agent, list_rules
from vera_shared.office.dispatch.canary import executor_projects
from vera_shared.office.executors.broker_config import (
    PROVIDERS,
    BrokerWorker,
    configured_workers,
)
from vera_shared.office.executors.broker_prompt import (
    current_rules,
    run_text,
    task_prompt,
)
from vera_shared.office.executors.broker_repo import OfferedTask
from vera_shared.office.executors.developer_settings import (
    PARALLEL_MAX,
    WALL_RANGE,
    DeveloperSettings,
    SavedDeveloper,
    SettingsChanged,
    save_developer,
    saved_developers,
)
from vera_shared.office.pick import reserve

from dashboard.console import agent_prompts, server_developer_models
from dashboard.console.actions import require_same_origin

log = logging.getLogger(__name__)
_NAMES = {"agent:codex": "Codex", "agent:claude": "Claude", "agent:opencode": "OpenCode"}
_Model = Annotated[str, Field(min_length=1, max_length=128)]
_Key = Annotated[str, Query(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")]


class DeveloperUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    principal: str = Field(min_length=1, max_length=64)
    model: _Model
    models: list[_Model] | None = Field(max_length=100, description="Отмеченные модели; null — все модели подписки.")
    model_limits: dict[_Model, Annotated[int, Field(ge=1, le=PARALLEL_MAX)]] = Field(
        max_length=100, description="Сколько прогонов каждой модели идёт сразу.")
    wall_timeout_s: int = Field(ge=WALL_RANGE[0], le=WALL_RANGE[1])
    expected_version: int = Field(ge=0, le=2**53 - 1)


class ReserveUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    percent: float = Field(ge=0, lt=100, allow_inf_nan=False)
    expected_version: int = Field(ge=0, le=2**53 - 1)


def _unique(names: list[str] | None) -> tuple[str, ...] | None:
    return None if names is None else tuple(dict.fromkeys(names))


def _workers() -> tuple[BrokerWorker, ...]:
    try:
        return configured_workers()
    except ValueError:
        log.error("OFFICE_BROKER_EXECUTORS is not readable")
        raise HTTPException(503, "Список серверных разработчиков на сервере записан с ошибкой.") from None


def _worker(principal: str) -> BrokerWorker:
    worker = next((w for w in _workers() if w.principal == principal), None)
    if worker is None:
        raise HTTPException(404, "Такого разработчика нет на сервере. Обновите страницу.")
    return worker


def _row(worker: BrokerWorker, saved: SavedDeveloper | None,
         catalog: list[dict[str, Any]] | None) -> dict[str, Any]:
    now = saved.settings.over(worker) if saved else worker
    ready = None if catalog is None else {
        name for name in server_developer_models.runnable(catalog, PROVIDERS[worker.capability], worker.account_id)
        if worker.may_run(name)}
    return {"principal": worker.principal, "name": _NAMES[worker.capability],
            "provider": PROVIDERS[worker.capability], "model": now.model,
            "models": None if now.models is None else list(now.models),
            "choices": server_developer_models.choices(now, ready), "wall_timeout_s": now.wall_timeout_s,
            "limit_max": 1 if worker.capability not in ("agent:codex", "agent:claude") else PARALLEL_MAX,
            "version": saved.version if saved else 0}


async def developers(response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    workers = _workers()
    saved = await saved_developers()
    async with get_session() as s:
        kept = await reserve.current(s)
    try:
        catalog: list[dict[str, Any]] | None = await server_developer_models.catalog() if workers else []
    except HTTPException:
        catalog = None  # Брокер молчит: числа и срок всё равно можно поменять
    return {"items": [_row(w, saved.get(w.principal), catalog) for w in workers],
            "projects": sorted(executor_projects()), "models_known": catalog is not None, "wall_range": WALL_RANGE,
            "reserve": {"percent": kept.percent, "version": kept.version},
            "rules": [agent_prompts.entry("vera", row) for row in await list_rules()]}


async def sample(principal: _Key, project: _Key, response: Response) -> dict[str, str]:
    """Весь текст, который разработчик получит с карточкой-примером этого проекта."""
    response.headers["Cache-Control"] = "no-store"
    worker = _worker(principal)
    task = OfferedTask("", 0, "main", "primer-kartochki", project, "Пример: название карточки",
                       "Пример: заметка карточки", next_action="Пример: что нужно сделать")
    policy = await load_policy(project, worker.principal)
    parts = (policy.prompt, task_prompt(task, await current_rules(project)))
    instruction = (await get_agent("office_executor", runtime=True))["prompt"]
    return {"text": run_text(instruction, project, task.task_id, "\n\n".join(p for p in parts if p))}


async def save(body: DeveloperUpdate, response: Response) -> dict[str, int]:
    response.headers["Cache-Control"] = "no-store"
    worker = _worker(body.principal)
    if body.models is not None and body.model not in body.models:
        raise HTTPException(422, "Отметьте модель, которая выбрана основной.")
    before = (await saved_developers()).get(worker.principal)
    known = {worker.model, *((before.settings.model, *(before.settings.models or ())) if before else ())}
    added = {body.model, *(body.models or ())} - known
    if added and added - server_developer_models.runnable(
            await server_developer_models.catalog(), PROVIDERS[worker.capability], worker.account_id):
        raise HTTPException(422, "Этот разработчик не может запустить одну из моделей. Обновите список.")
    # поднятый числом у модели предел потом опускается обратно, самое большее до значения из .env
    shared = min(before.settings.max_parallel, worker.max_parallel) if before else worker.max_parallel
    try:
        settings = DeveloperSettings(
            model=body.model, models=_unique(body.models), model_limits=body.model_limits,
            # общий предел не показан, поэтому он не должен молча урезать число у модели
            max_parallel=max(shared, *body.model_limits.values()), wall_timeout_s=body.wall_timeout_s)
        saved = await save_developer(worker.principal, settings, body.expected_version)
    except SettingsChanged:
        raise HTTPException(409, "Настройки уже изменились. Обновите их и повторите.") from None
    except ValueError:
        raise HTTPException(422, "Проверьте модели, число запусков и срок.") from None
    log.info("server developer settings saved: %s version %s", worker.principal, saved.version)
    return {"version": saved.version}


async def save_reserve(body: ReserveUpdate, response: Response) -> dict[str, int]:
    """Порог остатка лимита: один для серверных, облачных и локальных разработчиков."""
    response.headers["Cache-Control"] = "no-store"
    try:
        saved = await reserve.save(body.percent, body.expected_version)
    except reserve.ReserveChanged:
        raise HTTPException(409, "Настройки уже изменились. Обновите их и повторите.") from None
    log.info("developer reserve saved: version %s", saved.version)
    return {"version": saved.version}


WRITE = [Depends(require_same_origin)]
