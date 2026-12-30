"""Current prompts from the owning runtimes. Never reconstruct prompts from request logs."""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any, Literal

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from vera_shared.llm import agent_registry, prompt_choice
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import outbound, prompt_feedback, sniffer
from dashboard.console.actions import require_same_origin
from dashboard.console.prompt_code_rules import rule_count

log = logging.getLogger(__name__)
Project = Literal["vera", "sniffer"]
AgentId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")]
Version = Annotated[int, Field(ge=0, le=2**53 - 1)]
TemplateState = Literal["code", "current", "changed", "unknown"]
Prompt = Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)]


class Update(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    project: Project
    id: AgentId
    prompt: Prompt
    expected_version: Version


class Entry(BaseModel):
    model_config = ConfigDict(strict=True)
    id: AgentId
    name: str
    workflow: str
    queue: str | None
    prompt: Prompt
    version: Version
    fields: list[str] = Field(default_factory=list)
    # Sniffer keeps its own templates and does not report their state.
    template_state: TemplateState | None = None
    can_undo: bool = False


def entry(project: Project, raw: Any) -> dict[str, Any]:
    row = Entry.model_validate(raw)
    return {"project": project, **row.model_dump(), "code_rules": rule_count(row.id) if project == "vera" else 0}


async def _list(project: Project) -> list[dict[str, Any]]:
    raw = (await agent_registry.list_agents() if project == "vera"
           else (await sniffer._call("broker_agents"))["items"])
    rows = [entry(project, item) for item in raw]
    if not rows or len({item["id"] for item in rows}) != len(rows):
        raise ValueError("Missing or duplicate agent")
    return rows


async def _listed(project: Project) -> list[dict[str, Any]]:
    """`_list` в срок 8 с. Сбой (срок, отказ, чужой ответ) пишется в журнал и идёт дальше."""
    async with outbound.watch("agent list failed", logger=log, project=project):
        return await asyncio.wait_for(_list(project), 8)


async def prompts(response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    projects: tuple[Project, ...] = ("vera", "sniffer")
    results = await asyncio.gather(*(_listed(p) for p in projects), return_exceptions=True)
    items, unavailable = [], []
    for key, result in zip(projects, results, strict=True):
        if isinstance(result, BaseException):
            unavailable.append(key)
        else:
            items.extend(result)
    return {"items": items, "unavailable": unavailable}


async def save(request: Request, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        body = Update.model_validate(await request.json())
    except (ValidationError, ValueError):
        raise HTTPException(422, "Проверьте проект, агента, текст и версию промпта.") from None
    return await save_update(body)


async def save_update(body: Update) -> dict[str, Any]:
    if not body.prompt.strip():
        raise HTTPException(422, "Введите промпт.")
    try:
        if body.project == "vera":
            raw = await agent_registry.save_prompt(body.id, body.prompt, body.expected_version)
        else:
            raw = await sniffer._call("update_broker_agent", {
                "agent_id": body.id, "prompt": body.prompt, "expected_version": body.expected_version,
            })
            error = raw.get("error")
            if error == "version_conflict":
                raise RuntimeError
            if error == "not_found":
                raise KeyError
            if error == "invalid_settings":
                raise ValueError
    except KeyError:
        raise HTTPException(404, "Агент не найден.") from None
    except RuntimeError:
        raise HTTPException(409, "Промпт уже изменился. Скопируйте правки и загрузите актуальную версию.") from None
    except ValueError:
        raise HTTPException(422, "Проверьте длину промпта и обязательные переменные шаблона.") from None
    try:
        result = entry(body.project, raw)
    except ValidationError:
        outbound.note("agent prompt save failed", error="InvalidReply", logger=log, project=body.project)
        raise HTTPException(503, "Не удалось подтвердить сохранение промпта.") from None
    if result["id"] != body.id:
        outbound.note("agent prompt save failed", error="ForeignAgent", logger=log, project=body.project)
        raise HTTPException(503, "Вернулся другой агент. Обновите список.")
    await prompt_feedback.note_edit("prompt", project=body.project, agent=body.id, text=body.prompt)
    return result


class RoleUpdate(Update):
    project: Literal["vera"]


class FullUpdate(RoleUpdate):
    tool: AgentId
    expected_tool_version: Version
    prompt: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    shared_prefix: Prompt | None = None


def _role(item: dict) -> dict:
    return {"project": "vera", **{key: item[key] for key in ("id", "name", "prompt", "version")},
            "template_state": item.get("template_state"), "can_undo": item.get("can_undo", False),
            "tools": [entry("vera", tool) for tool in item["tools"]]}


async def roles(response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return {"items": [_role(item) for item in await agent_registry.list_roles()]}


async def save_role(request: Request, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        data = await request.json()
        if isinstance(data, dict) and "tool" in data:
            full = FullUpdate.model_validate(data)
            await agent_registry.save_combined(
                full.id, full.tool, full.prompt, full.expected_version,
                full.expected_tool_version, shared_prefix=full.shared_prefix,
            )
            await prompt_feedback.note_edit("role_prompt", project="vera", agent=full.tool, text=full.prompt)
            row = next(r for r in await agent_registry.list_roles() if r["id"] == full.id)
            return {"item": _role(row)}
        body = RoleUpdate.model_validate(data)
        saved = await agent_registry.save_role(body.id, body.prompt, body.expected_version)
    except KeyError:
        raise HTTPException(404, "Должность не найдена.") from None
    except RuntimeError:
        raise HTTPException(409, "Правила сотрудника изменились. Загрузите актуальную версию.") from None
    except ValueError:
        raise HTTPException(422, "Проверьте длину, переменные шаблона и общую инструкцию должности.") from None
    await prompt_feedback.note_edit("role_prompt", project="vera", agent=body.id, text=body.prompt)
    tools = next(item["tools"] for item in await agent_registry.list_roles() if item["id"] == body.id)
    return {"item": _role({**saved, "tools": tools})}


class Choice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    kind: prompt_choice.Kind
    id: AgentId
    action: prompt_choice.Action
    expected_version: Version
    template_sha: str | None = Field(None, max_length=64, description="Из GET agents/prompts/compare. Нужен для take и keep.")


async def compare(kind: prompt_choice.Kind, id: AgentId, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await prompt_choice.compare_prompt(kind, id)
    except KeyError:
        raise HTTPException(404, "Промпт не найден.") from None


async def choose(body: Choice, response: Response) -> dict[str, Any]:
    """take — взять шаблон из кода, keep — оставить свой текст, undo — вернуть прежний текст."""
    response.headers["Cache-Control"] = "no-store"
    try:
        text = await prompt_choice.choose_prompt(body.kind, body.id, body.action, body.expected_version, body.template_sha)
    except prompt_choice.NothingToUndo:
        raise HTTPException(409, "Прежний текст не записан.") from None
    except KeyError:
        raise HTTPException(404, "Промпт не найден.") from None
    except RuntimeError:
        raise HTTPException(409, "Промпт или шаблон в коде уже изменился. Обновите сравнение.") from None
    except ValueError:
        raise HTTPException(422, "В прежнем тексте другие переменные шаблона, вернуть его нельзя.") from None
    if body.action != "keep":
        await prompt_feedback.note_edit("role_prompt" if body.kind == "role" else "prompt", project="vera",
                                        agent=body.id, text=text, revert=body.action == "undo")
    return await prompt_choice.compare_prompt(body.kind, body.id)


WRITE = [Depends(require_same_origin)]
