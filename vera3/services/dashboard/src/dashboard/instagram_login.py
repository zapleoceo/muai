"""Instagram-логин — встроен в дашборд, тот же UX-паттерн что у gmail_oauth.

Аккаунт личный (не мультиарендный), прокси не нужен — сессия для него уже
успешно логинилась с этого же сервера в другом проекте, датацентр-IP сам по
себе не проблема. Флоу как в Stepan2 (app/api/_routes_channels.py):
логин по username/password → при 2FA/challenge показываем форму кода →
довершаем → сохраняем cl.get_settings() (encrypted) в instagram_sessions.

Пароль НИКОГДА не логируется и не сохраняется — живёт только в памяти
процесса на время флоу (until verify или до TTL), нужен исключительно чтобы
довершить 2FA повторным login(verification_code=...).

/api/instagram/start   (GET)  — owner-only, форма username/password
/api/instagram/start   (POST) — логин; при 2FA/challenge → форма кода
/api/instagram/verify  (POST) — код подтверждения → сохранить сессию
"""
from __future__ import annotations

import logging
import secrets
import time
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_sources import InstagramSessionRow

from dashboard.auth import COOKIE_NAME, require_owner
from dashboard.csrf import same_origin_or_403
from dashboard.ui.shell import standalone_html

log = logging.getLogger(__name__)
router = APIRouter()

# Флоу живут в памяти процесса (single-owner админка, рестарт дашборда —
# не проблема, просто начнёшь логин заново). TTL — не висеть вечно с паролем.
_FLOW_TTL_S = 600
_flows: dict[str, dict[str, Any]] = {}


def _prune_flows() -> None:
    now = time.monotonic()
    dead = [fid for fid, f in _flows.items() if now - f["ts"] > _FLOW_TTL_S]
    for fid in dead:
        _flows.pop(fid, None)


def _page(title: str, body_html: str, *, code: int = 200) -> HTMLResponse:
    return HTMLResponse(standalone_html(title, body_html), status_code=code)


_FORM = """
<h1>📸 Подключить Instagram</h1>
<form method="post" action="/api/instagram/start">
  <label for="instagram-username">Имя пользователя Instagram</label>
  <input id="instagram-username" name="username" autocomplete="username" required>
  <p class="mute">Введите имя из профиля Instagram без @. Если входите по телефону,
  укажите + и код страны.</p>
  <label for="instagram-password">Пароль</label>
  <input id="instagram-password" name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Войти</button>
</form>
{error}
<p class="mute"><a href="/sources">← к источникам</a></p>
"""


@router.get("/api/instagram/start", response_class=HTMLResponse)
async def instagram_start_form(request: Request):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    return _page("Instagram — вход", _FORM.format(error=""))


@router.post("/api/instagram/start", response_class=HTMLResponse)
async def instagram_start(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    _prune_flows()

    from instagrapi import Client
    from instagrapi.exceptions import ChallengeRequired, TwoFactorRequired

    user, pw = username.strip().removeprefix("@"), password
    if not user or not pw:
        return _page("Instagram — вход",
                     _FORM.format(error='<p class="err">Заполни оба поля</p>'))

    try:
        cl = Client()
        cl.delay_range = [2, 5]
        if await _run_in_thread(cl.login, user, pw) is False or not cl.user_id:
            raise _IncompleteSession()
        await _save_session(user, cl)
    except TwoFactorRequired:
        fid = secrets.token_hex(8)
        _flows[fid] = {"client": cl, "kind": "2fa", "username": user,
                       "password": pw, "ts": time.monotonic()}
        return _page("Instagram — код подтверждения", _verify_form(fid))
    except ChallengeRequired:
        fid = secrets.token_hex(8)
        _flows[fid] = {"client": cl, "kind": "challenge", "ts": time.monotonic()}
        return _page("Instagram — код подтверждения", _verify_form(fid))
    except Exception as e:
        log.warning("Instagram login failed (%s)", type(e).__name__)
        return _page("Instagram — вход",
                     _FORM.format(error=f'<p class="err">{_failure_message(e)}</p>'))

    return _done_page(user)


def _verify_form(flow_id: str) -> str:
    return f"""
<h1>Instagram — код подтверждения</h1>
<p class="mute">Instagram прислал код (SMS/email/приложение) или запросил 2FA.</p>
<form method="post" action="/api/instagram/verify">
  <input type="hidden" name="flow_id" value="{flow_id}">
  <label for="instagram-code">Код подтверждения</label>
  <input id="instagram-code" name="code" autocomplete="one-time-code" inputmode="numeric" required autofocus>
  <button type="submit">Подтвердить</button>
</form>
"""


@router.post("/api/instagram/verify", response_class=HTMLResponse)
async def instagram_verify(
    request: Request,
    flow_id: str = Form(...),
    code: str = Form(...),
):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    _prune_flows()
    # НЕ pop() здесь — если verify ниже упадёт (напр. Instagram отказывает
    # с feedback_required — это бывает без всякой связи с самим кодом), флоу
    # должен остаться живым для повторной попытки с тем же клиентом/челленджем.
    # Иначе форма "Instagram — код подтверждения" рисуется повторно, но
    # ссылается на уже мёртвый flow_id — любой retry гарантированно валится
    # с "Флоу истёк", маскируя настоящую ошибку.
    flow = _flows.get(flow_id)
    if flow is None:
        return _page("Ошибка", "<h1 class='err'>Флоу истёк, начни заново</h1>"
                     "<p><a href='/api/instagram/start'>← начать заново</a></p>", code=400)

    cl = flow["client"]
    code = code.strip()
    if not code:
        return _page("Instagram — код подтверждения",
                     _verify_form(flow_id) + '<p class="err">Введите код из Instagram.</p>')
    username = flow.get("username") or getattr(cl, "username", "") or "unknown"
    try:
        if flow["kind"] == "challenge":
            cl.challenge_code_handler = lambda _u, _c: code
            await _run_in_thread(cl.challenge_resolve, cl.last_json)
        else:
            result = await _run_in_thread(cl.login, flow["username"], flow["password"],
                                          verification_code=code)
            if result is False:
                raise _IncompleteSession()
        if not cl.user_id:
            raise _IncompleteSession()
        await _save_session(username, cl)
    except Exception as e:
        log.warning("Instagram verification failed (%s)", type(e).__name__)
        flow["ts"] = time.monotonic()  # продлить TTL на время повторной попытки
        return _page("Instagram — код подтверждения",
                     _verify_form(flow_id) + f'<p class="err">{_failure_message(e, verifying=True)}</p>')

    _flows.pop(flow_id, None)
    return _done_page(username)


class _IncompleteSession(RuntimeError):
    """Instagram returned without a confirmed account session."""


def _failure_message(error: Exception, *, verifying: bool = False) -> str:
    from instagrapi.exceptions import (
        BadPassword,
        FeedbackRequired,
        PleaseWaitFewMinutes,
    )

    if isinstance(error, (FeedbackRequired, PleaseWaitFewMinutes)):
        return "Instagram временно ограничил попытки входа. Попробуйте позже."
    if isinstance(error, BadPassword):
        return "Instagram не принял данные входа. Проверьте имя пользователя и пароль."
    if verifying:
        return "Instagram не подтвердил подключение. Проверьте код или начните вход заново."
    return (
        "Instagram не подтвердил подключение. Попробуйте войти по имени пользователя из профиля."
    )


async def _save_session(username: str, cl: Any) -> None:
    settings_json = cl.get_settings()
    import json
    enc = encrypt(json.dumps(settings_json))
    async with get_session() as s:
        existing = (await s.execute(
            select(InstagramSessionRow).where(InstagramSessionRow.username == username)
        )).scalar_one_or_none()
        if existing:
            existing.session_json_enc = enc
            existing.is_active = True
            existing.last_polled_at = None
        else:
            s.add(InstagramSessionRow(username=username, session_json_enc=enc,
                                      is_active=True))
    log.info("Instagram сессия сохранена: @%s", username)


def _done_page(username: str) -> HTMLResponse:
    return _page("Готово", f"<h1>✓</h1><p>Instagram подключён: "
                 f"<b>@{_esc(username)}</b></p>"
                 "<p class='mute'>Ингестор подхватит сессию сам "
                 "(проверка раз в 10 мин, если ждал — иначе следующий poll).</p>"
                 "<p><a href='/sources'>← к источникам</a></p>")


def _esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


async def _run_in_thread(fn, *args, **kwargs):
    import asyncio
    return await asyncio.to_thread(fn, *args, **kwargs)
