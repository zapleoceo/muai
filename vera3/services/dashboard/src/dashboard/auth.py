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

from dashboard import closed_sessions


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
LOGIN_USED = "Вход уже использован. Нажмите кнопку ещё раз, если не поможет, подождите до 5 минут."
LOGIN_STALE = "Вход не подтверждён или устарел. Нажмите кнопку ещё раз, если не поможет, подождите до 5 минут."
LOGIN_UNAVAILABLE = "Вход сейчас недоступен. Нажмите кнопку ещё раз через минуту."
LOGOUT_NOT_SAVED = "В этом браузере вы вышли, но сервер не записал выход: база недоступна."
LOGOUT_ALL_FAILED = "Не удалось закрыть входы: база недоступна. Все входы пока работают, повторите через минуту."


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


def session_claims(token: str | None) -> tuple[str, int] | None:
    """(ключ входа, время входа) по подписи, сроку и OWNER_ID; закрытие здесь не проверяется.

    Номер входа — сама подписанная строка: формат прежний, cookie годится и до, и после выкладки."""
    payload = read_signed(token)
    if payload is None:
        return None
    # payload = "owner:<owner_id>:<issued_ts>"
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "owner":
        return None
    try:
        owner_in_token = int(parts[1])
        issued = int(parts[2])
    except ValueError:
        return None
    if owner_in_token != OWNER_ID or time.time() - issued > TTL:
        return None
    return closed_sessions.key_of(payload), issued


def _verify(token: str | None) -> bool:
    """Подпись, срок, владелец и не закрыт ли вход (память, которую обновляет `SessionCheck`)."""
    claims = session_claims(token)
    return claims is not None and not closed_sessions.is_closed(*claims)


async def close_session(token: str | None) -> None:
    claims = session_claims(token)
    if claims is not None:
        await closed_sessions.close(claims[0])


def issue_session(login_at: int | None = None) -> tuple[str, int]:
    return _sign(f"owner:{OWNER_ID}:{login_at or closed_sessions.unique_login_time()}"), TTL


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


OAUTH_STATE_TTL_S = 600  # 10 минут на прохождение consent
