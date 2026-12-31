"""Хранение входа OAuth у апстрима: грант целиком лежит в `secret_enc` под ключом хаба."""
from __future__ import annotations

import json
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import allow_longer, get_session
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.db.models_hub import HubUpstreamRow
from vera_shared.hub.google_connectors import google_access, grant_fits
from vera_shared.hub.secrets import HubKeyMissing, seal, unseal
from vera_shared.hub.upstream_oauth import OAuthError, refresh_grant
from vera_shared.timeutil import utc_naive_now

#: Обмен токена у чужого сервера: до 15 с на каждую фазу запроса (`upstream_oauth.TIMEOUT_S`).
RENEW_S = 120


class LoginRequired(Exception):
    """Входа нет или он отозван: поможет только новый вход владельца."""


def login_secret(upstream_id: int) -> str:
    """Имя в `console_secrets`: регистрация клиента и начатый вход этого коннектора."""
    return f"hub_oauth:{upstream_id}"


def open_grant(stored: str) -> dict[str, Any]:
    return json.loads(unseal(stored))


async def discard_pending_login(session: AsyncSession, upstream_id: int) -> None:
    """Revoke a pending or already exchanged login while holding the upstream lock."""
    login = await session.get(ConsoleSecretRow, login_secret(upstream_id), with_for_update=True)
    if login is None:
        return
    login.generation += 1
    login.updated_at = utc_naive_now()
    if not login.value_enc:
        return
    try:
        stored = open_grant(login.value_enc)
        if not isinstance(stored, dict):
            raise ValueError("Invalid OAuth login state")
        if "pending" in stored:
            del stored["pending"]
            login.value_enc = seal(json.dumps(stored))
    except (InvalidToken, HubKeyMissing, ValueError):
        login.value_enc = None
        login.verified_at = None


async def save_grant(upstream_id: int, url: str, grant: dict[str, Any], *,
                     login_generation: int | None = None) -> bool:
    """False — настройки коннектора изменились или этот вход заменили новым."""
    async with get_session() as session:
        row = await session.get(HubUpstreamRow, upstream_id, with_for_update=True)
        if row is None or row.auth_kind != "oauth" or row.url != url:
            return False
        if not grant_fits(google_access(row.project, row.slug), grant, url):
            return False
        if login_generation is not None:
            login = await session.get(ConsoleSecretRow, login_secret(upstream_id), with_for_update=True)
            if login is None or login.generation != login_generation:
                return False
        row.secret_enc = seal(json.dumps(grant))
        row.health, row.health_error, row.health_at = "unknown", "", None
        row.updated_at = utc_naive_now()
        await session.commit()
        return True


async def renew_grant(upstream_id: int, stale: str, http: httpx.AsyncClient, *,
                      expected_url: str | None = None) -> dict[str, Any]:
    """Сменить токен `stale`. Строка заперта на время обмена: обновляет только один, остальные
    получают уже сохранённый грант. Новый грант записан до того, как его кто-то увидит."""
    async with get_session() as session:
        # Замок строки держат, пока чужой сервер отвечает: ждать его и простаивать под ним законно.
        await allow_longer(session, lock_s=RENEW_S, idle_s=RENEW_S)
        row = await session.get(HubUpstreamRow, upstream_id, with_for_update=True)
        if row is None or row.auth_kind != "oauth" or not row.secret_enc:
            raise LoginRequired
        google = google_access(row.project, row.slug)
        if expected_url is not None and (google is None or row.url != expected_url):
            raise LoginRequired
        grant = open_grant(row.secret_enc)
        if google is not None and not google.accepts_for(grant, row.url):
            raise LoginRequired
        if grant["access"] != stale:
            return grant
        try:
            grant = await refresh_grant(http, grant)
            if google is not None and not google.accepts(grant):
                raise OAuthError("rejected")
        except OAuthError as exc:
            if exc.reason not in ("rejected", "client"):
                raise
            row.secret_enc = None
            if exc.reason == "client":
                await session.execute(
                    update(ConsoleSecretRow).where(ConsoleSecretRow.name == login_secret(upstream_id))
                    .values(value_enc=None, generation=ConsoleSecretRow.generation + 1,
                            updated_at=utc_naive_now()))
            await session.commit()
            raise LoginRequired from exc
        # updated_at не трогаем: смена токена — не правка настроек, кеши и сессия MCP живут дальше
        row.secret_enc = seal(json.dumps(grant))
        await session.commit()
        return grant
