"""Internal-service auth — shared by claude.py/query.py/events.py.

Was defined three times (near-identically) across those files, and a fourth
copy grew in brain-search. The comparison itself now lives in
`vera_shared.auth.internal_secret_ok` — the only place both services can
share, since they don't import each other. This module is just the
gateway-side HTTP shape.

Fail-closed: no secret configured = no access. The old copies were
fail-OPEN — if INTERNAL_SECRET was unset/empty the check silently passed
whatever the caller sent. docker-compose.yml requires the var
(`INTERNAL_SECRET:?must be set`), so it never bit in practice, but a
misconfigured non-compose deployment would go fully open with zero signal.

Ключ слушателя (`VOICE_LISTENER_TOKEN`, `Authorization: Bearer`) открывает только
адреса слушателя — `LISTENER_ROUTES`. Остальной шлюз его не принимает: там
проверяется только `X-Internal-Secret`. Значение ключа не попадает ни в журнал,
ни в текст отказа.
"""
from __future__ import annotations

import hmac

from fastapi import HTTPException
from vera_shared.auth import internal_secret_ok

from gateway.config import get_settings

#: Всё, куда ходит слушатель на ноутбуке (vera-listener: sender, command_outbox,
#: device). Ключ слушателя годится только здесь; тест сверяет список с маршрутами.
LISTENER_ROUTES = frozenset({
    ("POST", "/v1/voice/session"),
    ("POST", "/v1/voice/command"),
    ("PUT", "/v1/voice/command/{command_id}/audio"),
    ("POST", "/v1/voice/status"),
})


def check_internal_secret(provided: str | None) -> None:
    if not internal_secret_ok(provided, get_settings().internal_secret):
        raise HTTPException(401, "invalid internal secret")


def _bearer_matches(authorization: str | None, expected: str) -> bool:
    scheme, _, provided = (authorization or "").partition(" ")
    return bool(expected) and scheme.lower() == "bearer" and hmac.compare_digest(
        provided.strip().encode(), expected.encode())


def check_voice_listener_token(authorization: str | None) -> None:
    """Свой токен слушателя, не INTERNAL_SECRET: утечка одного не открывает другое."""
    expected = get_settings().voice_listener_token
    if not expected:
        raise HTTPException(503, "voice clip upload disabled")
    if not _bearer_matches(authorization, expected):
        raise HTTPException(401, "invalid voice listener token",
                            headers={"WWW-Authenticate": "Bearer"})


def check_listener_key(authorization: str | None) -> bool:
    """Адрес слушателя: предъявлен ли его ключ.

    True — ключ верен. False — заголовка нет: слушатель без ключа, и маршрут
    проверяет прежний `X-Internal-Secret` (так выкладка ничего не ломает).
    Заголовок есть, но ключ неверен или на сервере не задан — 401.
    """
    if not authorization:
        return False
    if not _bearer_matches(authorization, get_settings().voice_listener_token):
        raise HTTPException(401, "invalid voice listener token",
                            headers={"WWW-Authenticate": "Bearer"})
    return True
