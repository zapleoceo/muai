"""Сессия пульта и одноразовый код входа с dima.veranda.my.

Виджет Telegram принимает один домен на бота, поэтому вход проходит на дашборде, а пульт
получает подписанный код: он живёт минуту и годится только браузеру с тем же nonce.
"""
from __future__ import annotations

import hashlib
import os
import re
import time

from fastapi import HTTPException, Request, Response

from dashboard.auth import OWNER_ID, read_signed, sign

CONSOLE_COOKIE = "vera3_console"
NONCE_COOKIE = "vera3_console_nonce"
SSO_STATE_COOKIE = "vera3_console_sso"
CODE_TTL_S = 60
NONCE_TTL_S = 600
IDLE_TTL_S = 24 * 3600
MAX_TTL_S = 7 * 24 * 3600
ROTATE_AFTER_S = 3600
CLOCK_SKEW_S = 5
_STATE = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"sso:([0-9]{1,20}):([0-9a-f]{64}):([0-9]{10})")
_SESSION = re.compile(r"console:([0-9]{1,20}):([0-9]{10}):([0-9]{10})")


def console_base_url() -> str:
    return os.environ.get("CONSOLE_BASE_URL", "https://my.zapleo.com").rstrip("/")


def dashboard_base_url() -> str:
    return os.environ.get("DASHBOARD_BASE_URL", "https://dima.veranda.my").rstrip("/")


def state_of(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


def is_state(value: str) -> bool:
    return _STATE.fullmatch(value) is not None


def issue_code(state: str) -> str:
    return sign(f"sso:{OWNER_ID}:{state}:{int(time.time())}")


def code_matches(code: str, nonce: str) -> bool:
    claims = _CODE.fullmatch(read_signed(code) or "")
    if claims is None or claims[1] != str(OWNER_ID):
        return False
    age = time.time() - int(claims[3])
    return claims[2] == state_of(nonce) and -CLOCK_SKEW_S <= age <= CODE_TTL_S


def set_session(response: Response, login_at: int | None = None) -> None:
    now = int(time.time())
    token = sign(f"console:{OWNER_ID}:{login_at or now}:{now}")
    response.set_cookie(CONSOLE_COOKIE, token, max_age=IDLE_TTL_S, httponly=True,
                        secure=True, samesite="lax", path="/")


# Отозванные входы (login_at → когда). Дашборд — один процесс uvicorn, и открытые потоки
# живут в нём же: после перезапуска потоков нет, а кука у браузера уже удалена выходом.
_revoked: dict[int, float] = {}


def revoke_login(login_at: int) -> None:
    """Выход: все куки этого входа (в том числе открытые потоки в других вкладках) недействительны."""
    now = time.time()
    for stale in [k for k, at in _revoked.items() if now - at > MAX_TTL_S]:
        del _revoked[stale]
    _revoked[login_at] = now


def session_times(token: str | None) -> tuple[int, int] | None:
    """(время входа, время выдачи) действующей сессии или None."""
    claims = _SESSION.fullmatch(read_signed(token) or "")
    if claims is None or claims[1] != str(OWNER_ID):
        return None
    login_at, issued = int(claims[2]), int(claims[3])
    if login_at in _revoked:
        return None
    now = time.time()
    if not login_at <= issued <= now + CLOCK_SKEW_S:
        return None
    if now - issued > IDLE_TTL_S or now - login_at > MAX_TTL_S:
        return None
    return login_at, issued


def require_console(request: Request, response: Response) -> None:
    times = session_times(request.cookies.get(CONSOLE_COOKIE))
    if times is None:
        raise HTTPException(401, "unauthorized")
    if time.time() - times[1] > ROTATE_AFTER_S:
        set_session(response, login_at=times[0])
