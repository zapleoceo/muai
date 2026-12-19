"""Хаб MCP: запись апстримов и агентов. Токен показывается один раз, секреты апстрима не читаются."""
from __future__ import annotations

from typing import Annotated, Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.hub.names import PROJECTS, HubNameError
from vera_shared.hub.repo_agents import (
    create_agent,
    list_agents,
    rotate_agent,
    update_agent,
)
from vera_shared.hub.repo_upstreams import list_upstreams, save_upstream
from vera_shared.hub.secrets import HubKeyMissing

from dashboard.console.vera.gate import WRITE, section_router
from dashboard.hub_forms import grants_from_form, upstream_from_form

router = section_router()
_Id = Annotated[int, Field(ge=1, le=2**63 - 1)]
NO_STORE = {"Cache-Control": "no-store"}


class UpstreamBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: _Id | None = None
    project: str = Field(max_length=16)
    slug: str = Field(max_length=16)
    title: str = Field(default="", max_length=128)
    transport: str = Field(default="http", max_length=8)
    url: str = Field(default="", max_length=2000)
    command: str = Field(default="", max_length=2000)
    auth_kind: str = Field(default="none", max_length=8)
    auth_header: str = Field(default="", max_length=64)
    enabled: bool = True
    hint: str = Field(default="", max_length=2000)
    timeout_s: int = Field(default=30, ge=1, le=120)
    max_concurrency: int = Field(default=4, ge=1, le=16)
    secret: str = ""
    clear_secret: bool = False


class AgentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: _Id | None = None
    name: str = Field(default="", max_length=32)
    allow: list[Annotated[str, Field(max_length=100)]] = Field(default_factory=list, max_length=200)
    enabled: bool = True
    note: str = Field(default="", max_length=500)


class RotateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: _Id


def _public_url(url: str) -> str:
    """Адрес без логина, пароля и параметров запроса: в ответ и на экран они не попадают."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", "")) if host else ""


def _fields(body: UpstreamBody) -> dict[str, Any]:
    data = body.model_dump(exclude={"id", "secret", "clear_secret", "enabled"})
    return {**data, "enabled": "on" if body.enabled else ""}


async def _keep_stored(spec: Any, upstream_id: int) -> None:
    """Правка не затирает то, чего нет на экране: каталог хаба и адрес с параметрами."""
    stored = next((u for u in await list_upstreams() if u.id == upstream_id), None)
    if stored is None:
        raise LookupError(f"upstream {upstream_id} not found")
    spec.category_id, spec.summary = stored.category_id, stored.summary
    spec.direct_for, spec.cache_ttl_s = list(stored.direct_for or []), stored.cache_ttl_s
    if spec.url == _public_url(stored.url):
        spec.url = stored.url


@router.get("/hub/admin")
async def vera_hub_admin() -> dict[str, Any]:
    """Список для правки: у апстрима только признак «секрет задан», у агента — начало токена."""
    return {"projects": [{"key": key, "title": title} for key, title in PROJECTS.items()],
            "upstreams": [{"id": u.id, "project": u.project, "slug": u.slug, "title": u.title,
                           "transport": u.transport, "url": _public_url(u.url), "command": list(u.command or []),
                           "auth_kind": u.auth_kind, "auth_header": u.auth_header,
                           "has_secret": bool(u.secret_enc), "enabled": u.enabled, "hint": u.hint,
                           "timeout_s": u.timeout_s, "max_concurrency": u.max_concurrency}
                          for u in await list_upstreams()],
            "agents": [{"id": a.id, "name": a.name, "token_prefix": a.token_prefix, "allow": list(a.allow or []),
                        "enabled": a.enabled, "note": a.note} for a in await list_agents()]}


@router.post("/hub/upstream", dependencies=WRITE)
async def vera_hub_upstream(body: UpstreamBody) -> dict[str, bool]:
    if len(body.secret) > 2000:
        raise HTTPException(422, "Секрет слишком длинный")
    try:
        spec = upstream_from_form(_fields(body))
        if body.id is not None:
            await _keep_stored(spec, body.id)
        await save_upstream(spec, body.id, secret=body.secret.strip() or None,
                            clear_secret=body.clear_secret)
    except (HubNameError, LookupError, HubKeyMissing) as error:
        raise HTTPException(422, str(error)) from error
    return {"ok": True}


@router.post("/hub/agent", dependencies=WRITE)
async def vera_hub_agent(body: AgentBody, response: Response) -> dict[str, Any]:
    response.headers.update(NO_STORE)
    grants = grants_from_form(body.allow)
    if "*" in grants:
        raise HTTPException(422, "Право на все серверы здесь не выдаётся: укажите проект или проект/сервер")
    try:
        if body.id is None:
            return {"ok": True, "token": await create_agent(body.name.strip(), grants, body.note)}
        await update_agent(body.id, grants, body.enabled, body.note)
    except (HubNameError, LookupError) as error:
        raise HTTPException(422, str(error)) from error
    return {"ok": True}


@router.post("/hub/agent/rotate", dependencies=WRITE)
async def vera_hub_rotate(body: RotateBody, response: Response) -> dict[str, Any]:
    response.headers.update(NO_STORE)
    try:
        return {"ok": True, "token": await rotate_agent(body.id)}
    except LookupError as error:
        raise HTTPException(404, "Агент не найден") from error
