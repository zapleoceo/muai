"""Служебные ключи client_info записи экземпляра и очистка того, что прислал клиент.

Клиент не может записать ключ из `_SERVER_KEYS`: его пишет только сервер.
"""
from __future__ import annotations

from itertools import islice
from typing import Any

SESSION_KEY = "session"
DUTY_KEY = "_machine_duty"
#: Server-only binding of a revocable recovery key to the session: {"sha256", "bound_at", "epoch"}.
RECOVERY_KEY = "_recovery"
MAX_CLIENT_INFO_KEYS = 20
#: The public id of the OAuth client whose token made the last entry. A record for the owner, it proves no session.
OAUTH_CLIENT_KEY = "_oauth_client"
_SERVER_KEYS = (DUTY_KEY, SESSION_KEY, RECOVERY_KEY, "_passport_poll", "_pm_presence", "_office_listener",
                "_broker_account", "_signal", OAUTH_CLIENT_KEY)


def _clean_info(client_info: dict[str, Any] | None) -> dict[str, Any]:
    items = ((str(key)[:64], value) for key, value in (client_info or {}).items()
             if str(key) not in _SERVER_KEYS)
    return {key: str(value)[:200] for key, value in islice(items, MAX_CLIENT_INFO_KEYS)}


def _stored_session(info: dict[str, Any]) -> str | None:
    session = info.get(SESSION_KEY)
    return session if isinstance(session, str) and session else None
