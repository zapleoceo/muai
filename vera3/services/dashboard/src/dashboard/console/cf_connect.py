"""Токен Cloudflare из пульта: проверить, сохранить зашифрованным, отключить. Наружу — только статус."""
from __future__ import annotations

import logging
import os
import re
from typing import Any

from cryptography.fernet import InvalidToken
from vera_shared import crypto
from vera_shared.timeutil import utc_naive_now

from dashboard.console import cloudflare_verify, secrets_repo
from dashboard.console.sites_contracts import CfConnection

SECRET = "cloudflare_analytics"
DEFAULT_ACCOUNT = "865824c3e1d2ced02b16adb355616363"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,200}")
_log = logging.getLogger(__name__)

# причины отказа → фраза владельцу и HTTP-код; текст Cloudflare сюда не попадает
REFUSALS: dict[str, tuple[int, str]] = {
    "format": (422, "Это не похоже на токен Cloudflare: вставь его целиком, без пробелов и кавычек."),
    "invalid": (422, "Cloudflare не принял токен: он неверный, отозван или истёк."),
    "no_analytics": (422, "Токен действует, но не читает аналитику: нужно право "
                          "Account Analytics: Read для аккаунта zapleo."),
    "unavailable": (502, "Cloudflare сейчас не отвечает — попробуй ещё раз через минуту."),
    "no_key": (503, "На сервере не задан ключ шифрования TOKEN_SECRET — токен не сохранён."),
}


class ConnectRefused(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.status, self.message = REFUSALS[code]


def account() -> str:
    return os.environ.get("CF_ANALYTICS_ACCOUNT", "").strip() or DEFAULT_ACCOUNT


def _env_token() -> str:
    return os.environ.get("CF_ANALYTICS_TOKEN", "").strip()


async def _stored() -> tuple[str, Any] | None:
    found = await secrets_repo.read(SECRET)
    if found is None:
        return None
    try:
        return crypto.decrypt(found[0]), found[1]
    except (InvalidToken, ValueError):
        _log.warning("stored cloudflare token cannot be decrypted; falling back to env")
        return None


async def current_token() -> str:
    """Токен из пульта главнее CF_ANALYTICS_TOKEN из окружения."""
    stored = await _stored()
    return stored[0] if stored else _env_token()


async def status() -> CfConnection:
    stored = await _stored()
    if stored:
        return CfConnection(connected=True, source="console", verified_at=stored[1])
    return CfConnection(connected=bool(_env_token()), source="server" if _env_token() else None)


async def connect(raw: Any, transport: Any = None) -> CfConnection:
    token = raw.strip() if isinstance(raw, str) else ""
    if not _TOKEN.fullmatch(token):
        raise ConnectRefused("format")
    if not crypto.token_secret():
        raise ConnectRefused("no_key")
    try:
        await cloudflare_verify.verify(token, account(), transport=transport)
    except cloudflare_verify.TokenRejected as error:
        raise ConnectRefused(error.code) from None
    await secrets_repo.write(SECRET, crypto.encrypt(token), utc_naive_now())
    _log.info("cloudflare analytics token connected from the console")
    return await status()


async def disconnect() -> CfConnection:
    if await secrets_repo.remove(SECRET):
        _log.info("cloudflare analytics token disconnected from the console")
    return await status()
