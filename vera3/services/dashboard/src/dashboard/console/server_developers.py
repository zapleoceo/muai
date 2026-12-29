"""Студия → Агенты → Разработчик: настройки серверных разработчиков (docs/server-developers.md)."""
from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.inbox.policy import load_policy
from vera_shared.llm.agent_registry import get_agent, list_rules
from vera_shared.office.dispatch.canary import executor_projects
from vera_shared.office.executors.broker_config import (
    PROVIDERS,
    BrokerWorker,
    configured_workers,
)
from vera_shared.office.executors.broker_prompt import (
    WORKSPACE_RULES,
    current_rules,
    run_text,
    task_prompt,
)
from vera_shared.office.executors.broker_repo import OfferedTask
from vera_shared.office.executors.developer_settings import (
    EFFORTS,
    IDLE_RANGE,
    PARALLEL_MAX,
    WALL_RANGE,
    DeveloperSettings,
    SavedDeveloper,
    SettingsChanged,
    save_developer,
    saved_developers,
)

from dashboard.console import agent_prompts, broker_models
from dashboard.console.actions import require_same_origin

log = logging.getLogger(__name__)
_NAMES = {"agent:codex": "Codex", "agent:claude": "Claude"}
_Model = Annotated[str, Field(min_length=1, max_length=128)]
_Key = Annotated[str, Query(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")]


class DeveloperUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    principal: str = Field(min_length=1, max_length=64)
    model: _Model
    models: list[_Model] | None = Field(max_length=100, description="Отмеченные модели; null — все модели подписки.")
    max_parallel: int = Field(ge=1, le=PARALLEL_MAX)
    projects: list[_Model] | None = Field(min_length=1, max_length=100, description="null — все проекты исполнителей.")
    wall_timeout_s: int = Field(ge=WALL_RANGE[0], le=WALL_RANGE[1])
    idle_timeout_s: int = Field(ge=IDLE_RANGE[0], le=IDLE_RANGE[1])
    effort: _Model | None = Field(description="null — как решит сама модель.")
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
            "projects": None if now.projects is None else sorted(now.projects), "account": worker.account_id,
            "wall_timeout_s": now.wall_timeout_s, "idle_timeout_s": now.idle_timeout_s, "effort": now.effort,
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
            "projects": sorted(executor_projects()), "workspace_rules": WORKSPACE_RULES,
            "rules": [agent_prompts.entry("vera", row) for row in await list_rules()],
            "offered": offered, "parallel_max": PARALLEL_MAX, "wall_range": WALL_RANGE, "idle_range": IDLE_RANGE,
            "efforts": EFFORTS}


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


async def save(body: DeveloperUpdate, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    worker = _worker(body.principal)
    if body.models is not None and body.model not in body.models:
        raise HTTPException(422, "Отметьте модель, которая выбрана основной.")
    before = (await saved_developers()).get(worker.principal)
    known = {worker.model, *((before.settings.model, *(before.settings.models or ())) if before else ())}
    added = {body.model, *(body.models or ())} - known
    if added and added - set((await _offered())[PROVIDERS[worker.capability]]):
        raise HTTPException(422, "Брокер сейчас не отдаёт одну из моделей. Обновите список.")
    if set(body.projects or ()) - executor_projects() - set((before and before.settings.projects) or ()):
        raise HTTPException(422, "Серверные разработчики не работают с одним из проектов. Обновите список.")
    try:
        settings = DeveloperSettings(
            model=body.model, max_parallel=body.max_parallel, models=_unique(body.models),
            projects=_unique(body.projects), wall_timeout_s=body.wall_timeout_s, idle_timeout_s=body.idle_timeout_s,
            effort=body.effort)
        saved = await save_developer(worker.principal, settings, body.expected_version)
    except SettingsChanged:
        raise HTTPException(409, "Настройки уже изменились. Обновите их и повторите.") from None
    except ValueError:
        raise HTTPException(422, "Проверьте модели и число карточек.") from None
    log.info("server developer settings saved: %s version %s", worker.principal, saved.version)
    return {"item": _row(worker, saved)}


WRITE = [Depends(require_same_origin)]
