"""OAuth grants for the room, personal memory and the separate Telegram connector."""
from __future__ import annotations

import os

from mcp.server.auth.provider import AuthorizeError
from vera_shared import telegram_duet as duet
from vera_shared.hub.oauth import HUB, HUB_RESOURCE, HUB_SCOPES, hub_actors

from vera_mcp.room_oauth_config import (
    MEMORY_SCOPE_NAMES,
    PUBLIC_ORIGIN,
    RESOURCE,
    SCOPES,
    allowed_actors,
)

ROOM = "room"
MEMORY = "memory"
MEMORY_PATH = "/mcp/memory"
MEMORY_RESOURCE = f"{PUBLIC_ORIGIN}{MEMORY_PATH}"
MEMORY_SCOPES = MEMORY_SCOPE_NAMES
RESOURCES = {ROOM: RESOURCE, MEMORY: MEMORY_RESOURCE, duet.TELEGRAM: duet.RESOURCE,
             HUB: HUB_RESOURCE}
REALM_SCOPES = {ROOM: SCOPES, MEMORY: MEMORY_SCOPES, duet.TELEGRAM: duet.SCOPES, HUB: HUB_SCOPES}
ALL_SCOPES = [*SCOPES, *MEMORY_SCOPES, *duet.SCOPES, *HUB_SCOPES]


def _names(variable: str, default: str = "") -> frozenset[str]:
    return frozenset(filter(None, (x.strip() for x in
                     os.environ.get(variable, default).split(","))))


def memory_actors() -> frozenset[str]:
    """Кому владелец может выдать память. Пусто по умолчанию: это вся личная память."""
    return _names("MEMORY_OAUTH_ACTORS")


def actors_for(realm: str) -> frozenset[str]:
    if realm == duet.TELEGRAM:
        return frozenset({duet.ACTOR}) if duet.pinned_client() else frozenset()
    if realm == MEMORY:
        return memory_actors()
    if realm == HUB:
        return hub_actors()
    return allowed_actors() if realm == ROOM else frozenset()


def public_client_hosts() -> frozenset[str]:
    """Хосты callback, которым можно регистрироваться без секрета (PKCE обязателен).
    claude.ai и ChatGPT регистрируют себя через DCR публичным клиентом."""
    return frozenset(h.lower() for h in _names("OAUTH_PUBLIC_CLIENT_HOSTS", "claude.ai,chatgpt.com"))


def realm_of_resource(resource: str | None) -> str | None:
    """Ресурс гранта → мир. Гранты до разделения ресурса не несли — это комната."""
    if resource in (None, RESOURCE):
        return ROOM
    return next((name for name, url in RESOURCES.items() if url == resource), None)


def requested_realm(resource: str | None,
                    scopes: list[str] | None) -> tuple[str, list[str]]:
    """Мир запроса и его области. Мир — по resource, без него — по областям.

    Чужие для мира области отбрасываются, а не валят вход: клиент вправе
    попросить всё из `scopes_supported` сервера, но токен получит только свой мир.
    """
    if resource is not None:
        realm = realm_of_resource(resource)
        if realm is None:
            raise AuthorizeError("invalid_request", "Unknown resource")
    elif scopes and set(scopes) <= set(MEMORY_SCOPES):
        realm = MEMORY
    elif scopes and set(scopes) <= set(HUB_SCOPES):
        realm = HUB
    elif not scopes or set(scopes) <= set(SCOPES):
        realm = ROOM
    else:
        raise AuthorizeError("invalid_scope", "Scopes of one resource only")
    own = REALM_SCOPES[realm]
    defaults = [duet.READ, duet.SEARCH] if realm == duet.TELEGRAM else own
    kept = [s for s in scopes or defaults if s in own]
    if not kept:
        raise AuthorizeError("invalid_scope", "No scope of this resource requested")
    return realm, kept
