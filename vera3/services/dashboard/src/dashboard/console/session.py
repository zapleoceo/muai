"""Сессия пульта и одноразовый код входа с dima.veranda.my.

Виджет Telegram принимает один домен на бота, поэтому вход проходит на дашборде, а пульт
получает подписанный код: он живёт минуту и годится только браузеру с тем же nonce.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import time

from fastapi import HTTPException, Request, Response
from vera_shared.inbox.runtime_rapid import known_browsers

from dashboard import closed_sessions
from dashboard.auth import OWNER_ID, read_signed, sign
from dashboard.closed_sessions import SessionCheckUnavailable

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
_CODE = re.compile(r"sso:([0-9]{1,20}):([0-9a-f]{64}):([0-9]{10}):([0-9a-f]{64}):([0-9]{1,10})")
# sid — у каждого входа свой: по нему выход отзывает именно этот вход. Куки без sid (до 081)
# не принимаются: после выката все старые входы завершаются, вход один раз заново.
_SESSION = re.compile(r"console:([0-9]{1,20}):([0-9a-f]{32}):([0-9]{10}):([0-9]{10})")


def console_base_url() -> str:
    return os.environ.get("CONSOLE_BASE_URL", "https://my.zapleo.com").rstrip("/")


def dashboard_base_url() -> str:
    return os.environ.get("DASHBOARD_BASE_URL", "https://dima.veranda.my").rstrip("/")


def state_of(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


def is_state(value: str) -> bool:
    return _STATE.fullmatch(value) is not None


def issue_code(state: str, key: str, login_at: int) -> str:
    """key и login_at — вход дашборда, который выдал код: после его закрытия код не принимается."""
    return sign(f"sso:{OWNER_ID}:{state}:{int(time.time())}:{key}:{login_at}")


def code_login(code: str, nonce: str) -> tuple[str, int] | None:
    """(ключ и время входа, выдавшего код) или None; закрытие проверяет `closed_sessions.admit`."""
    claims = _CODE.fullmatch(read_signed(code) or "")
    if claims is None or claims[1] != str(OWNER_ID):
        return None
    age = time.time() - int(claims[3])
    if claims[2] != state_of(nonce) or not -CLOCK_SKEW_S <= age <= CODE_TTL_S:
        return None
    return claims[4], int(claims[5])


def set_session(response: Response, login_at: int | None = None, sid: str | None = None) -> None:
    login_at = login_at or closed_sessions.login_time()
    issued = max(int(time.time()), login_at)
    token = sign(f"console:{OWNER_ID}:{sid or secrets.token_hex(16)}:{login_at}:{issued}")
    response.set_cookie(CONSOLE_COOKIE, token, max_age=IDLE_TTL_S, httponly=True,
                        secure=True, samesite="lax", path="/")


def login_key(sid: str) -> str:
    return closed_sessions.key_of(f"console:{sid}")


def _signed_claims(token: str | None) -> tuple[str, int, int] | None:
    """Проверить подпись, владельца и даты без проверки срока и отзыва."""
    claims = _SESSION.fullmatch(read_signed(token) or "")
    if claims is None or claims[1] != str(OWNER_ID):
        return None
    sid, login_at, issued = claims[2], int(claims[3]), int(claims[4])
    now = time.time()
    if not login_at <= issued <= now + CLOCK_SKEW_S:
        return None
    return sid, login_at, issued


def _claims(token: str | None) -> tuple[str, int, int] | None:
    claims = _signed_claims(token)
    if claims is None:
        return None
    _, login_at, issued = claims
    now = time.time()
    if now - issued > IDLE_TTL_S or now - login_at > MAX_TTL_S:
        return None
    return claims


async def _denial_reason(token: str | None) -> str:
    """Причина только для отказа; не разрешает вход и не продлевает сессию."""
    claims = _signed_claims(token)
    if claims is None:
        return "unknown"
    sid, login_at, _ = claims
    key = login_key(sid)
    # За пределами срока хранения отзыва его отсутствие уже ничего не доказывает.
    if time.time() - login_at >= closed_sessions.repo.KEEP.total_seconds():
        return "unknown"
    try:
        await closed_sessions.refresh(key, login_at, sid, fresh=True)
    except SessionCheckUnavailable:
        return "unknown"
    if closed_sessions.is_closed(key, login_at):
        return "revoked"
    return "expired" if _claims(token) is None else "unknown"


def session_times(token: str | None) -> tuple[int, int] | None:
    """(время входа, время выдачи) по подписи и срокам; отзыв проверяет `active_session`."""
    claims = _claims(token)
    return None if claims is None else (claims[1], claims[2])


async def active_session(token: str | None) -> tuple[str, int, int] | None:
    """Действующая и не отозванная сессия или None; сбой проверки — SessionCheckUnavailable."""
    claims = _claims(token)
    if claims is None:
        return None
    sid, login_at, _ = claims
    key = login_key(sid)
    await closed_sessions.refresh(key, login_at, sid)
    return None if closed_sessions.is_closed(key, login_at) else claims


async def revoke(token: str | None) -> None:
    """Выход: закрыть этот вход; повтор и параллельный выход — без ошибки."""
    claims = _claims(token)
    if claims is not None:
        await closed_sessions.close(login_key(claims[0]), claims[0])


async def require_console(request: Request, response: Response) -> None:
    try:
        claims = await active_session(request.cookies.get(CONSOLE_COOKIE))
    except SessionCheckUnavailable as error:
        raise HTTPException(503, "проверка входа недоступна") from error
    if claims is None:
        reason = await _denial_reason(request.cookies.get(CONSOLE_COOKIE))
        raise HTTPException(401, "unauthorized", headers={"X-Vera-Session-Reason": reason})
    sid, login_at, issued = claims
    request.state.console_sid = sid
    await known_browsers.remember(request)
    if time.time() - issued > ROTATE_AFTER_S:
        set_session(response, login_at=login_at, sid=sid)
