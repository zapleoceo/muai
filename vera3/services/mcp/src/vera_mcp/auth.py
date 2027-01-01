"""Bearer-аутентификация MCP-эндпоинта.

Токен MCP_TOKEN (один) и/или MCP_TOKENS (`claude:xxx,codex:yyy`) — отдельный
секрет, не INTERNAL_SECRET: утечка токена агента не открывает внутренние
эндпоинты сервисов. Имя токена попадает в `mcp_audit.client`.

Fail-closed: ни одного токена в окружении — любой запрос получает 401.

ROOM_TOKENS (тот же формат) — токены комнаты агентов: запрос с таким токеном
уходит на отдельный MCP-сервер, где есть только room_*-инструменты, без личной
памяти. Один и тот же токен в обоих наборах — ошибка старта (неясно, куда вести).
"""
from __future__ import annotations

import hmac
import logging
import os
from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose
from vera_shared import flags
from vera_shared import telegram_duet as duet
from vera_shared.hub import google as google_hub
from vera_shared.hub import wiki as wiki_hub
from vera_shared.office.acl import (
    OfficePrincipal,
    check_disjoint,
    parse_registry,
    resolve,
)
from vera_shared.room.source_kind import AGENT, SERVICE, writing_as
from vera_shared.token_lists import (
    MIN_TOKEN_LEN,
    is_strong_token,
    repeated_tokens,
    split_token_entries,
)

from vera_mcp.hub_delegate import delegated_client, hub_clients
from vera_mcp.room_source_kind import static_source_kind
from vera_mcp.root_seat import ROOT_SEAT_SCOPE_KEY, seat_of

log = logging.getLogger(__name__)

DEFAULT_CLIENT = "default"
HEALTH_PATH = "/healthz"
CLIENT_SCOPE_KEY = "mcp_client"
OAUTH_CLIENT_SCOPE_KEY = "mcp_oauth_client"
REALM_SCOPE_KEY = "mcp_realm"
VERA_REALM = "vera"
ROOM_REALM = "room"
OFFICE_REALM = "office"
OFFICE_PREFIX = "/office/v1/"
OFFICE_PRINCIPAL_KEY = "office_principal"


class WeakTokenError(ValueError):
    """Токен короче MIN_TOKEN_LEN: сервис не должен стартовать с таким."""


def _pairs(raw: str | None) -> list[tuple[str, str]]:
    pairs = []
    for i, parts in enumerate(split_token_entries(raw, 2)):
        name, token = parts if len(parts) == 2 else ("", parts[0])
        pairs.append((name.strip() or f"token{i + 1}", token.strip()))
    return pairs


def _mcp_pairs(env: Mapping[str, str]) -> list[tuple[str, str]]:
    single = (env.get("MCP_TOKEN") or "").strip()
    head = [(DEFAULT_CLIENT, single)] if single else []
    return head + _pairs(env.get("MCP_TOKENS"))


def _room_pairs(env: Mapping[str, str]) -> list[tuple[str, str]]:
    return _pairs(env.get("ROOM_TOKENS"))


def _usable(pairs: list[tuple[str, str]]) -> dict[str, str]:
    # Повтор токена на лету = неясно, чьё имя писать в аудит: такой токен не открывает ничего.
    repeated = repeated_tokens(t for _, t in pairs)
    return {t: n for n, t in pairs if is_strong_token(t) and t not in repeated}


def _validated(pairs: list[tuple[str, str]], label: str, variables: str) -> dict[str, str]:
    repeated = repeated_tokens(t for _, t in pairs)
    if repeated:
        names = sorted({n for n, t in pairs if t in repeated})
        raise ValueError(f"{variables} lists the same token twice ({', '.join(names)}): "
                         "the client name would be ambiguous")
    weak = sorted(n for n, t in pairs if not is_strong_token(t))
    if weak:
        raise WeakTokenError(
            f"{label} tokens for {', '.join(weak)} are shorter than {MIN_TOKEN_LEN} "
            "characters; generate with `openssl rand -hex 32`")
    return {t: n for n, t in pairs}


def load_tokens(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """{токен: имя клиента}. Короткие и повторённые токены отбрасываются (при старте их
    ловит `validate_tokens`, здесь — защита на случай смены env на лету)."""
    return _usable(_mcp_pairs(os.environ if env is None else env))


def validate_tokens(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Как load_tokens, но короткий или повторённый токен — исключение с именем клиента."""
    return _validated(_mcp_pairs(os.environ if env is None else env), "MCP",
                      "MCP_TOKEN/MCP_TOKENS")


def load_room_tokens(env: Mapping[str, str] | None = None) -> dict[str, str]:
    return _usable(_room_pairs(os.environ if env is None else env))


def validate_room_tokens(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Короткий, повторённый или совпавший с MCP_TOKEN(S) токен — исключение."""
    source = os.environ if env is None else env
    named = _validated(_room_pairs(source), "ROOM", "ROOM_TOKENS")
    shared = sorted(named[t] for t in set(named) & {t for _, t in _mcp_pairs(source)})
    if shared:
        raise ValueError(f"ROOM_TOKENS reuse an MCP token ({', '.join(shared)}): "
                         "a room token must not open the owner's memory")
    return named


def load_office_registry(env: Mapping[str, str] | None = None) -> dict[str, OfficePrincipal]:
    """Битый OFFICE_SERVICE_TOKENS на лету = пустой реестр (все 401); при старте ловит validate."""
    try:
        return parse_registry((os.environ if env is None else env).get("OFFICE_SERVICE_TOKENS"))
    except ValueError:
        log.error("OFFICE_SERVICE_TOKENS is invalid; office intake refuses all requests")
        return {}


def validate_office_tokens(env: Mapping[str, str] | None = None) -> dict[str, OfficePrincipal]:
    """Старт: битая запись, короткий токен или токен MCP/комнаты — исключение."""
    source = os.environ if env is None else env
    registry = parse_registry(source.get("OFFICE_SERVICE_TOKENS"))
    check_disjoint(registry, {t for _, t in (*_mcp_pairs(source), *_room_pairs(source))})
    return registry


def allowed_rooms(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """Комнаты, открытые токенам комнаты (ROOM_NAMES, по умолчанию только main).
    Пока доступ общий для всех ROOM_TOKENS: привязки токена к комнате нет."""
    raw = flags.text("ROOM_NAMES", env) or "main"
    return frozenset(filter(None, (r.strip() for r in raw.split(","))))


def match_token(provided: str | None, tokens: Mapping[str, str]) -> str | None:
    """Имя клиента или None. Сравнивает со ВСЕМИ токенами без раннего выхода."""
    if not provided:
        return None
    found: str | None = None
    for token, name in tokens.items():
        if hmac.compare_digest(provided.encode(), token.encode()):
            found = name
    return found


def bearer_of(headers: list[tuple[bytes, bytes]]) -> str | None:
    for key, value in headers:
        if key.lower() == b"authorization":
            scheme, _, rest = value.decode("latin-1").partition(" ")
            return rest.strip() if scheme.lower() == "bearer" else None
    return None


def client_of(ctx: Any) -> str:
    """Имя клиента, которое middleware положил в scope запроса."""
    return ctx.request_context.request.scope.get(CLIENT_SCOPE_KEY, "unknown")


def oauth_client_of(ctx: Any) -> str | None:
    """The OAuth client id that the issuer confirmed. None for a static token or without a web request. It grants nothing."""
    try:
        request = ctx.request_context.request
    except ValueError:  # the SDK: no request in this context
        return None
    return request.scope.get(OAUTH_CLIENT_SCOPE_KEY) if request is not None else None


def _seated(service: str, headers: list[tuple[bytes, bytes]], scope: Scope) -> str:
    """The client name of a call. The dedicated agent of the hub is the keeper of one session: in the room,
    the memory and the Pult it works as that account, and the scope carries the session it keeps."""
    name = delegated_client(service, headers)
    family = next((v.decode("latin-1") for k, v in headers if k.lower() == b"x-vera-studio-family"), None)
    seat = seat_of(service, name, family)
    if seat is None:
        return name
    scope[ROOT_SEAT_SCOPE_KEY] = seat.session
    return seat.principal


MEMORY_PATH = "/mcp/memory"
OAUTH_PATHS = frozenset({
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-protected-resource/mcp/memory",
    "/.well-known/oauth-protected-resource/mcp/telegram",
    "/.well-known/oauth-protected-resource/hub/mcp",
    "/authorize", "/token", "/register", "/revoke",
    "/oauth/internal/consent"})


class BearerAuthMiddleware:
    """Чистый ASGI (не BaseHTTPMiddleware) — не буферизует стримы ответа."""

    def __init__(self, app: ASGIApp, room_oauth: Any = None) -> None:
        self.app = app
        self.room_oauth = room_oauth

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan" or (
                scope["type"] == "http" and scope.get("path") == HEALTH_PATH):
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # websocket и любой будущий тип сюда не ходят: закрываем, не пропуская
            await WebSocketClose(code=1008)(scope, receive, send)
            return
        path = scope.get("path", "")
        if path.startswith(OFFICE_PREFIX):
            # Сервисный токен живёт только здесь; на /mcp он не совпадёт ни с одним набором.
            principal = resolve(bearer_of(scope.get("headers", [])), load_office_registry())
            if principal is None:
                await JSONResponse({"error": "unauthorized", "retryable": False},
                                   status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            scope[OFFICE_PRINCIPAL_KEY] = principal
            scope[CLIENT_SCOPE_KEY], scope[REALM_SCOPE_KEY] = principal.name, OFFICE_REALM
            with writing_as(SERVICE):
                await self.app(scope, receive, send)
            return
        if self.room_oauth is not None and path in OAUTH_PATHS:
            from vera_mcp.oauth_discovery import discovery_response

            if (response := discovery_response(path)) is not None:
                await response(scope, receive, send)
                return
            scope[REALM_SCOPE_KEY] = ROOM_REALM
            await self.app(scope, receive, send)
            return
        if path == duet.PATH:
            await self._telegram(scope, receive, send)
            return
        if path == duet.HUB_PATH:
            await self._telegram_hub(scope, receive, send)
            return
        if path == google_hub.HUB_PATH:
            await self._google_hub(scope, receive, send)
            return
        if path == wiki_hub.HUB_PATH:
            await self._wiki_hub(scope, receive, send)
            return
        if path == MEMORY_PATH:
            await self._memory(scope, receive, send)
            return
        provided = bearer_of(scope.get("headers", []))
        client = match_token(provided, load_tokens())
        room_client = match_token(provided, load_room_tokens())
        if room_client == "office-qa":
            # Static worker only, before OAuth lookup and delegation.
            scope[CLIENT_SCOPE_KEY], scope[REALM_SCOPE_KEY] = room_client, "office-qa"
            await self.app(scope, receive, send)
            return
        kind = static_source_kind(room_client or client or DEFAULT_CLIENT)
        if room_client is None and self.room_oauth is not None and provided:
            grant = await self.room_oauth.load_access_token(provided)
            if grant is not None and grant.resource == f"{duet.OAUTH_ORIGIN}/mcp":
                room_client = grant.subject
                scope[OAUTH_CLIENT_SCOPE_KEY] = grant.client_id
                kind = getattr(grant, "source_kind", AGENT)
        if client is None and room_client is None:
            challenge = 'Bearer'
            if self.room_oauth is not None:
                challenge = ('Bearer resource_metadata="https://dima.veranda.my/'
                             '.well-known/oauth-protected-resource/mcp"')
            response = JSONResponse({"error": "unauthorized"}, status_code=401,
                                    headers={"WWW-Authenticate": challenge})
            await response(scope, receive, send)
            return
        # Совпадение с обоими наборами отсекает validate_room_tokens при старте;
        # если env сменили на лету — побеждает узкий мир комнаты, не личная память.
        headers = scope.get("headers", [])
        if room_client is not None:
            scope[CLIENT_SCOPE_KEY] = _seated(room_client, headers, scope)
            scope[REALM_SCOPE_KEY] = ROOM_REALM
        else:
            scope[CLIENT_SCOPE_KEY] = _seated(client or DEFAULT_CLIENT, headers, scope)
            scope[REALM_SCOPE_KEY] = VERA_REALM
        # Род автора — свойство токена, не имени: его читает record_event (room/source_kind).
        with writing_as(kind):
            await self.app(scope, receive, send)

    async def _telegram(self, scope: Scope, receive: Receive, send: Send) -> None:
        from vera_mcp.oauth_discovery import TELEGRAM_METADATA_PATH
        from vera_mcp.telegram_tools import DUET_SCOPES_KEY

        provided = bearer_of(scope.get("headers", []))
        grant = (await self.room_oauth.load_telegram_token(provided)
                 if self.room_oauth and duet.pinned_client() and provided else None)
        if grant is None:
            challenge = f'Bearer resource_metadata="{duet.OAUTH_ORIGIN}{TELEGRAM_METADATA_PATH}"'
            await JSONResponse({"error": "unauthorized"}, status_code=401,
                               headers={"WWW-Authenticate": challenge})(scope, receive, send)
            return
        # No forwarding header can substitute the subject authenticated by the issuer.
        scope[CLIENT_SCOPE_KEY] = grant.subject  # on the original scope too: the request log reads it there
        await self.app({**scope, "path": "/mcp", "raw_path": b"/mcp",
                        CLIENT_SCOPE_KEY: grant.subject, REALM_SCOPE_KEY: duet.TELEGRAM,
                        DUET_SCOPES_KEY: frozenset(grant.scopes)}, receive, send)

    async def _telegram_hub(self, scope: Scope, receive: Receive, send: Send) -> None:
        """`/mcp/telegram-hub`: only the hub's service token, for Duet, DOT and the BEER AI editor, only
        while the hub still lets that agent use the Telegram connector (read on every request)."""
        from vera_shared.db.engine import get_session
        from vera_shared.hub.telegram import hub_agent_may

        headers = scope.get("headers", [])
        provided = bearer_of(headers)
        service = (match_token(provided, load_room_tokens())
                   or match_token(provided, load_tokens()))
        if service is None or service not in hub_clients():
            await JSONResponse({"error": "unauthorized"}, status_code=401,
                               headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        agent = delegated_client(service, headers).removeprefix("hub/")
        if agent == service:
            # The hub names an agent only on tools/call. initialize, notifications/initialized and
            # the catalog's tools/list come without one: they only open a session and list the
            # six tools. A call without an agent is refused in telegram_hub_tools._call.
            scope[CLIENT_SCOPE_KEY] = service
        else:
            if not duet.hub_operations(agent):
                await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
                return
            async with get_session() as db:
                allowed = await hub_agent_may(db, agent)
            if not allowed:
                await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
                return
            scope[CLIENT_SCOPE_KEY] = f"hub/{agent}"
        await self.app({**scope, "path": "/mcp", "raw_path": b"/mcp",
                        REALM_SCOPE_KEY: duet.HUB_REALM}, receive, send)

    async def _google_hub(self, scope: Scope, receive: Receive, send: Send) -> None:
        """`/mcp/google-hub`: only the hub's service token, for Duet and DOT, only while the
        hub still lets that agent use the Google connector (read on every request)."""
        from vera_shared.db.engine import get_session

        headers = scope.get("headers", [])
        provided = bearer_of(headers)
        service = (match_token(provided, load_room_tokens())
                   or match_token(provided, load_tokens()))
        if service is None or service not in hub_clients():
            await JSONResponse({"error": "unauthorized"}, status_code=401,
                               headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        agent = delegated_client(service, headers).removeprefix("hub/")
        if agent == service:
            # The hub names an agent only on tools/call; initialize and tools/list come without
            # one and only open a session and list the tools. A call without one is refused in
            # google_hub_tools._call.
            scope[CLIENT_SCOPE_KEY] = service
        else:
            if agent not in google_hub.HUB_AGENTS:
                await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
                return
            async with get_session() as db:
                allowed = await google_hub.hub_agent_may(db, agent)
            if not allowed:
                await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
                return
            scope[CLIENT_SCOPE_KEY] = f"hub/{agent}"
        await self.app({**scope, "path": "/mcp", "raw_path": b"/mcp",
                        REALM_SCOPE_KEY: google_hub.HUB_REALM}, receive, send)

    async def _wiki_hub(self, scope: Scope, receive: Receive, send: Send) -> None:
        """`/mcp/wiki-hub`: only the hub's service token, for a hub agent whose `allow` covers `vera/wiki`,
        only while the connector is on (read on every request). Which agent may read the personal
        sections is decided by the tools, not here: any other agent is let in only to be refused there."""
        from vera_shared.db.engine import get_session

        headers = scope.get("headers", [])
        provided = bearer_of(headers)
        service = (match_token(provided, load_room_tokens())
                   or match_token(provided, load_tokens()))
        if service is None or service not in hub_clients():
            await JSONResponse({"error": "unauthorized"}, status_code=401,
                               headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        agent = delegated_client(service, headers).removeprefix("hub/")
        if agent == service:
            # The hub names an agent only on tools/call; initialize and tools/list come without one and
            # only open a session and list the tools. A call without one is refused in wiki_hub_tools._call.
            scope[CLIENT_SCOPE_KEY] = service
        else:
            async with get_session() as db:
                allowed = await wiki_hub.hub_agent_may(db, agent)
            if not allowed:
                await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
                return
            scope[CLIENT_SCOPE_KEY] = f"hub/{agent}"
        await self.app({**scope, "path": "/mcp", "raw_path": b"/mcp",
                        REALM_SCOPE_KEY: wiki_hub.HUB_REALM}, receive, send)

    async def _memory(self, scope: Scope, receive: Receive, send: Send) -> None:
        """`/mcp/memory`: личная память по OAuth-гранту памяти или по токену MCP.

        Токен и грант комнаты сюда не пускаются: у памяти свой ресурс."""
        provided = bearer_of(scope.get("headers", []))
        client = match_token(provided, load_tokens())
        if client is None and self.room_oauth is not None and provided:
            from vera_mcp.oauth_realms import MEMORY_SCOPES

            grant = await self.room_oauth.load_memory_token(provided)
            if grant is not None and set(MEMORY_SCOPES) <= set(grant.scopes):
                client = grant.subject
        if client is None:
            challenge = "Bearer"
            if self.room_oauth is not None:
                from vera_mcp.oauth_discovery import memory_challenge

                challenge = memory_challenge()
            await JSONResponse({"error": "unauthorized"}, status_code=401,
                               headers={"WWW-Authenticate": challenge})(scope, receive, send)
            return
        scope[CLIENT_SCOPE_KEY] = _seated(client, scope.get("headers", []), scope)
        scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        scope[REALM_SCOPE_KEY] = VERA_REALM
        await self.app(scope, receive, send)
