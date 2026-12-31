"""Хаб MCP: запись апстримов и агентов. Токен показывается один раз, секреты апстрима не читаются."""
from __future__ import annotations

from typing import Annotated, Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.hub.names import PROJECTS, HubNameError, valid_slug
from vera_shared.hub.repo_agents import (
    create_agent,
    list_agents,
    rotate_agent,
    update_agent,
)
from vera_shared.hub.repo_categories import list_categories
from vera_shared.hub.repo_upstreams import (
    forget_secret,
    list_upstreams,
    save_upstream,
    set_upstream_enabled,
)
from vera_shared.hub.secrets import HubKeyMissing
from vera_shared.hub.spec import TORRENT_SOURCES, takes_key
from vera_shared.hub.status import connector_view

from dashboard.console.session import dashboard_base_url
from dashboard.console.vera.gate import WRITE, section_router
from dashboard.console.vera.hub_catalog import visible_in_personal_hub
from dashboard.gmail_oauth_service import gmail_oauth_configured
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
    command: str | None = Field(default=None, max_length=2000)
    category_id: str | None = Field(default=None, max_length=16)
    auth_kind: str = Field(default="none", max_length=8)
    auth_header: str | None = Field(default=None, max_length=64)
    enabled: bool = True
    hint: str | None = Field(default=None, max_length=2000)
    timeout_s: int = Field(default=30, ge=1, le=120)
    max_concurrency: int = Field(default=4, ge=1, le=16)
    torrent_sources: list[str] | None = Field(default=None, max_length=5)
    secret: str = ""


class AgentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: _Id | None = None
    name: str = Field(default="", max_length=32)
    allow: list[Annotated[str, Field(max_length=100)]] | None = Field(default=None, max_length=200)
    enabled: bool | None = None
    note: str | None = Field(default=None, max_length=500)


class UpstreamSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str = Field(min_length=1, max_length=16)
    slug: str = Field(min_length=1, max_length=16)
    enabled: bool


class ForgetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: _Id


class RotateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: _Id
    request_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


def _public_url(url: str) -> str:
    """Адрес без логина, пароля и параметров запроса: в ответ и на экран они не попадают."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", "")) if host else ""


BAD_FIELDS = "Проверьте поля: имя, права и параметры сервера заданы неверно"
NOT_FOUND = "Запись не найдена"
KEY_NOT_TAKEN = "Вы ввели ключ, но выбран вход без него. Выберите другой тип ключа или очистите поле"
KEEP = ("command", "auth_header", "hint")


def _fields(body: UpstreamBody, stored: Any | None) -> dict[str, Any]:
    """Поля, которых экран не показывает (команда, заголовок, подсказка), при правке остаются прежними."""
    data = body.model_dump(exclude={"id", "secret", "enabled", "category_id", "torrent_sources"})
    old = {"command": "\n".join(stored.command or []) if stored else "",
           "auth_header": stored.auth_header if stored else "", "hint": stored.hint if stored else ""}
    for key in KEEP:
        if data[key] is None:
            data[key] = old[key]
    return {**data, "enabled": "on" if body.enabled else ""}


async def _stored(upstream_id: int | None) -> Any | None:
    if upstream_id is None:
        return None
    found = next((u for u in await list_upstreams() if u.id == upstream_id), None)
    if found is None:
        raise LookupError(f"upstream {upstream_id} not found")
    return found


def _keep_stored(spec: Any, stored: Any) -> None:
    """Правка не затирает то, чего нет на экране: каталог хаба и адрес с параметрами."""
    spec.category_id, spec.summary = stored.category_id, stored.summary
    spec.direct_for, spec.cache_ttl_s = list(stored.direct_for or []), stored.cache_ttl_s
    if spec.url == _public_url(stored.url):
        spec.url = stored.url


def _state(row: Any) -> dict[str, Any]:
    view = connector_view(row)
    return {key: view[key] for key in ("state", "login", "error")}


@router.get("/hub/admin")
async def vera_hub_admin() -> dict[str, Any]:
    """Только то, что нужно экрану. Команда, заголовок, подсказка и заметки остаются на сервере:
    в ответе лишь признак «задано»; у апстрима признак секрета, у агента начало токена."""
    gmail_setup = "/api/gmail/start" if gmail_oauth_configured() else None
    calendar_setup = f"{dashboard_base_url()}/sources/calendar/connect" if gmail_setup else None
    return {"categories": [{"id": cat.id, "title": cat.title} for cat in await list_categories()],
            "projects": [{"key": key, "title": title} for key, title in PROJECTS.items()],
            "upstreams": [{"id": u.id, "project": u.project, "slug": u.slug, "title": u.title,
                           **({"supported_sources": TORRENT_SOURCES,
                               "torrent_sources": getattr(u, "torrent_sources", None)}
                              if (u.project, u.slug) == ("vera", "torrent") else {}),
                           "category_id": u.category_id,
                           "transport": u.transport, "url": _public_url(u.url), "auth_kind": u.auth_kind,
                           "has_secret": bool(u.secret_enc), "has_command": bool(u.command),
                           "has_auth_header": bool(u.auth_header), "has_hint": bool(u.hint),
                           "enabled": u.enabled, **_state(u),
                           "personal_hub": visible_in_personal_hub(u.project, u.slug),
                           "setup_url": gmail_setup if (u.project, u.slug) == ("personal", "google") else None,
                           "calendar_setup_url": (calendar_setup if (u.project, u.slug) == ("personal", "google")
                                                  else None),
                           "timeout_s": u.timeout_s, "max_concurrency": u.max_concurrency}
                          for u in await list_upstreams()],
            "agents": [{"id": a.id, "name": a.name, "token_prefix": a.token_prefix, "allow": list(a.allow or []),
                        "enabled": a.enabled, "has_note": bool(a.note)} for a in await list_agents()]}


@router.post("/hub/upstream", dependencies=WRITE)
async def vera_hub_upstream(body: UpstreamBody) -> dict[str, bool]:
    if not valid_slug(body.slug.strip().lower()):
        raise HTTPException(422, "Короткое имя: от 2 до 16 латинских букв и цифр, первая — буква")
    if len(body.secret) > 2000:
        raise HTTPException(422, "Секрет слишком длинный")
    secret = body.secret.strip()
    if secret and not takes_key(body.auth_kind):
        raise HTTPException(422, KEY_NOT_TAKEN)
    try:
        stored = await _stored(body.id)
        spec = upstream_from_form(_fields(body, stored))
        if stored is not None:
            _keep_stored(spec, stored)
        if "category_id" in body.model_fields_set:
            if body.category_id and body.category_id not in {cat.id for cat in await list_categories()}:
                raise HTTPException(422, "Категория не найдена")
            spec.category_id = body.category_id or None
        spec.torrent_sources = body.torrent_sources
        await save_upstream(spec, body.id, secret=secret or None)
    except HubKeyMissing as error:
        raise HTTPException(503, "Ключ шифрования хаба не настроен") from error
    except LookupError as error:
        raise HTTPException(404, NOT_FOUND) from error
    except HubNameError as error:
        raise HTTPException(422, BAD_FIELDS) from error
    return {"ok": True}


@router.post("/hub/upstream/forget", dependencies=WRITE)
async def vera_hub_forget(body: ForgetBody) -> dict[str, bool]:
    try:
        await forget_secret(body.id)
    except LookupError as error:
        raise HTTPException(404, NOT_FOUND) from error
    return {"ok": True}


@router.post("/hub/upstream/enabled", dependencies=WRITE)
async def vera_hub_upstream_enabled(body: UpstreamSwitch) -> dict[str, bool]:
    if not visible_in_personal_hub(body.project, body.slug):
        raise HTTPException(404, NOT_FOUND)
    try:
        await set_upstream_enabled(body.project, body.slug, body.enabled)
    except LookupError as error:
        raise HTTPException(404, NOT_FOUND) from error
    return {"ok": True}


@router.post("/hub/agent", dependencies=WRITE)
async def vera_hub_agent(body: AgentBody, response: Response) -> dict[str, Any]:
    response.headers.update(NO_STORE)
    grants = grants_from_form(body.allow or [])
    if "*" in grants:
        raise HTTPException(422, "Право на все серверы здесь не выдаётся: укажите проект или проект/сервер")
    try:
        if body.id is None:
            return {"ok": True, "token": await create_agent(body.name.strip(), grants, body.note or "")}
        await update_agent(body.id, None if body.allow is None else grants, body.enabled, body.note)
    except LookupError as error:
        raise HTTPException(404, NOT_FOUND) from error
    except HubNameError as error:
        raise HTTPException(422, BAD_FIELDS) from error
    return {"ok": True}


@router.post("/hub/agent/rotate", dependencies=WRITE)
async def vera_hub_rotate(body: RotateBody, response: Response) -> dict[str, Any]:
    response.headers.update(NO_STORE)
    try:
        return {"ok": True, "token": await rotate_agent(body.id, body.request_id)}
    except HubKeyMissing as error:
        raise HTTPException(503, "Ключ шифрования хаба не настроен") from error
    except LookupError as error:
        raise HTTPException(404, "Агент не найден") from error
