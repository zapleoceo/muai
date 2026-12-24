"""Telegram Login Widget auth — порт из Vera 2.

Cookie payload теперь привязан к OWNER_ID — смена OWNER_TELEGRAM_ID
инвалидирует все ранее выпущенные сессии.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time

from fastapi import Cookie, HTTPException, Request


def _required_secret(name: str) -> str:
    # Пустой секрет делает HMAC подделываемым: cookie и Telegram-подпись для
    # публичного OWNER_ID собираются без знания ключа. Падаем на импорте.
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} must be set and non-empty for dashboard auth")
    return value


SESSION_SECRET = _required_secret("TOKEN_SECRET")
BOT_TOKEN = _required_secret("TELEGRAM_BOT_TOKEN")
OWNER_ID = int(os.environ["OWNER_TELEGRAM_ID"])
if OWNER_ID == 0:
    raise RuntimeError("OWNER_TELEGRAM_ID не должен быть 0 в проде")
COOKIE_NAME = "vera3_session"
TTL = 60 * 60 * 24 * 30  # 30 days
# Telegram widget auth_date — окно 5 минут (раньше было 24 часа).
WIDGET_AUTH_TTL_S = 300


def _sign(payload: str) -> str:
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def sign(payload: str) -> str:
    return _sign(payload)


def read_signed(token: str | None) -> str | None:
    """Подписанная строка без подписи или None, если подпись не сходится."""
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    expected = _sign(payload).rsplit(".", 1)[1]
    return payload if hmac.compare_digest(sig.encode(), expected.encode()) else None


def is_owner_session(token: str | None) -> bool:
    return _verify(token)


def _verify(token: str | None) -> bool:
    """HMAC + срок + binding к OWNER_ID."""
    payload = read_signed(token)
    if payload is None:
        return False
    # payload = "owner:<owner_id>:<issued_ts>"
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "owner":
        return False
    try:
        owner_in_token = int(parts[1])
        issued = int(parts[2])
    except ValueError:
        return False
    if owner_in_token != OWNER_ID:
        return False
    return time.time() - issued <= TTL


def issue_session() -> tuple[str, int]:
    return _sign(f"owner:{OWNER_ID}:{int(time.time())}"), TTL


def verify_telegram_auth(data: dict) -> int | None:
    """Проверяет подпись от Telegram Login Widget.

    Возвращает user_id если подпись валидна и не старше WIDGET_AUTH_TTL_S.
    """
    received_hash = data.get("hash")
    if not received_hash:
        return None
    fields = {k: v for k, v in data.items() if k != "hash"}
    check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret_key = hashlib.sha256(BOT_TOKEN.encode()).digest()
    computed = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        return None
    try:
        auth_date = int(fields.get("auth_date", "0"))
        if time.time() - auth_date > WIDGET_AUTH_TTL_S:
            return None
        return int(fields["id"])
    except (KeyError, ValueError):
        return None


def require_owner(request: Request,
                  vera3_session: str | None = Cookie(default=None)) -> None:
    if not vera3_session or not _verify(vera3_session):
        raise HTTPException(401, "unauthorized")


def get_bot_username() -> str:
    return os.environ.get("TELEGRAM_BOT_USERNAME", "Dimondra_Ai_Bot")


# ─── OAuth state (anti-CSRF для Gmail re-auth) ───────────────────────────────
# Stateless: подписываем timestamp тем же секретом. Не зависит от памяти
# процесса (переживает рестарт dashboard, работает при нескольких воркерах).
OAUTH_STATE_TTL_S = 600  # 10 минут на прохождение consent


def issue_oauth_state(mailbox: int = 0) -> str:
    """mailbox — строка gmail_accounts, которую переподключают; 0 — любой ящик."""
    return _sign(f"gmailoauth:{int(time.time())}:{mailbox}")


def verify_oauth_state(state: str | None) -> bool:
    parts = (read_signed(state) or "").split(":")
    if len(parts) != 3 or parts[0] != "gmailoauth" or not parts[2].isdigit():
        return False
    try:
        issued = int(parts[1])
    except ValueError:
        return False
    return time.time() - issued <= OAUTH_STATE_TTL_S


def oauth_state_mailbox(state: str) -> int:
    """Ящик из state, уже проверенного `verify_oauth_state`."""
    return int((read_signed(state) or "").split(":")[2])
