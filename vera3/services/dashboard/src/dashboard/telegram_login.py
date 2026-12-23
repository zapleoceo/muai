"""Owner-only Telegram pairing. Codes and 2FA live only in their POST requests."""
from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import secrets
import time
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from vera_shared.telegram_accounts import (
    check_telegram_target,
    save_telegram_slot,
    telegram_slots,
)

from dashboard.auth import COOKIE_NAME, require_owner
from dashboard.csrf import same_origin_or_403
from dashboard.ui.shell import standalone_html

log = logging.getLogger(__name__)
router = APIRouter()

_FLOW_TTL_S = 600
_flows: dict[str, dict[str, Any]] = {}


async def _prune_flows() -> None:
    now = time.monotonic()
    for fid, f in list(_flows.items()):
        if now - f["ts"] > _FLOW_TTL_S:
            client = f.get("client")
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.disconnect()
            _flows.pop(fid, None)


def _esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _page(title: str, body_html: str, *, code: int = 200) -> HTMLResponse:
    return HTMLResponse(standalone_html(title, body_html), status_code=code, headers={
        "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


def _phone_form(error: str = "", slot: str = "primary", name: str = "Основной") -> str:
    phone = _esc(os.getenv("TELEGRAM_PHONE", "")) if slot == "primary" else ""
    title = "Добавить Telegram" if slot == "new" else "Telegram · " + _esc(name)
    label = ('<label>Имя аккаунта<input name="name" maxlength="40" required '
             'placeholder="Например, Рабочий"></label>' if slot == "new" else "")
    return f"""
<h1>{title}</h1>
<p class="mute">Вера получит доступ к сообщениям этого аккаунта.
Код придёт в Telegram или по SMS после нажатия кнопки.</p>
<form method="post" action="/api/telegram/start" autocomplete="off">
  <input type="hidden" name="slot" value="{_esc(slot)}">
  {label}
  <label>Номер телефона<input name="phone" type="tel" value="{phone}" required></label>
  <button type="submit">Выслать код</button>
</form>
{error}
<p class="mute">Чтобы отменить вход, закройте вкладку.</p>
"""


def _code_form(flow_id: str, error: str = "") -> str:
    return f"""
<h1>✈️ Telegram — код из приложения</h1>
<p class="mute">Введи 5-значный код. Если включён облачный пароль (2FA) —
попросим его следующим шагом.</p>
<form method="post" action="/api/telegram/verify">
  <input type="hidden" name="flow_id" value="{flow_id}">
  <label>Код</label><input name="code" inputmode="numeric" autofocus required>
  <button type="submit">Подтвердить</button>
</form>
{error}
"""


def _password_form(flow_id: str, error: str = "") -> str:
    return f"""
<h1>✈️ Telegram — облачный пароль (2FA)</h1>
<p class="mute">У аккаунта включена двухэтапная проверка. Введи облачный пароль
Telegram (не код из SMS).</p>
<form method="post" action="/api/telegram/verify">
  <input type="hidden" name="flow_id" value="{flow_id}">
  <label>Облачный пароль</label><input name="password" type="password" autofocus required>
  <button type="submit">Войти</button>
</form>
{error}
"""


@router.get("/api/telegram/start", response_class=HTMLResponse)
async def telegram_start_form(request: Request, slot: str = "primary"):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    name = "Основной"
    if slot not in {"new", "primary"}:
        account = next((a for a in await telegram_slots() if a.id == slot), None)
        if not account:
            return _page("Telegram", "<p>Аккаунт не найден</p>", code=404)
        name = account.name
    return _page("Telegram — вход", _phone_form(slot=slot, name=name))


@router.post("/api/telegram/start", response_class=HTMLResponse)
async def telegram_start(request: Request, phone: str = Form(...), slot: str = Form("primary"),
                         name: str = Form("")):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    await _prune_flows()

    from telethon import TelegramClient
    from telethon.sessions import StringSession

    phone, name = phone.strip(), name.strip()
    try:
        revision = await check_telegram_target(phone, slot, name)
    except ValueError as exc:
        return _page("Telegram", _phone_form(f'<p class="err">{_esc(str(exc))}</p>', slot, name), code=400)

    client = TelegramClient(StringSession(), int(os.environ["TELEGRAM_API_ID"]),
                            os.environ["TELEGRAM_API_HASH"],
                            device_model="Vera 3.0 ingestor",
                            system_version="docker", app_version="3.0")
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except Exception as e:
        await client.disconnect()
        log.warning("telegram send_code failed: %s", type(e).__name__)
        return _page("Telegram", _phone_form('<p class="err">Не удалось получить код</p>', slot, name), code=400)

    fid = secrets.token_hex(24)
    _flows[fid] = {"client": client, "phone": phone, "slot": slot, "name": name, "revision": revision,
                   "browser": hashlib.sha256(request.cookies[COOKIE_NAME].encode()).digest(),
                   "hash": sent.phone_code_hash, "await_pwd": False,
                   "ts": time.monotonic()}
    return _page("Telegram — код", _code_form(fid))


@router.post("/api/telegram/verify", response_class=HTMLResponse)
async def telegram_verify(
    request: Request,
    flow_id: str = Form(...),
    code: str = Form(""),
    password: str = Form(""),
):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    await _prune_flows()
    flow = _flows.get(flow_id)
    if not flow or flow["browser"] != hashlib.sha256(request.cookies[COOKIE_NAME].encode()).digest():
        return _page("Ошибка", "<h1 class='err'>Флоу истёк, начни заново</h1>"
                     "<p><a href='/api/telegram/start'>← начать заново</a></p>", code=400)

    from telethon.errors import SessionPasswordNeededError

    client = flow["client"]
    try:
        if flow["await_pwd"]:
            if not password.strip():
                return _page("Telegram — 2FA", _password_form(
                    flow_id, '<p class="err">Введи облачный пароль</p>'))
            await client.sign_in(password=password.strip())
        else:
            await client.sign_in(flow["phone"], code.strip(),
                                 phone_code_hash=flow["hash"])
    except SessionPasswordNeededError:
        flow["await_pwd"] = True
        return _page("Telegram — 2FA", _password_form(flow_id))
    except Exception as e:
        log.warning("telegram sign_in failed: %s", type(e).__name__)
        form = _password_form if flow["await_pwd"] else _code_form
        return _page("Telegram — вход",
                     form(flow_id, '<p class="err">Не удалось войти. Проверьте введённые данные.</p>'))

    from telethon.sessions import StringSession
    _flows.pop(flow_id, None)
    try:
        me = await client.get_me()
        if not me or not me.id:
            return _page("Telegram", "<p>Аккаунт не подтверждён</p>", code=400)
        try:
            await save_telegram_slot(flow["phone"], flow["slot"], flow["name"], flow["revision"],
                                     me.id, StringSession.save(client.session))
        except ValueError as exc:
            return _page("Telegram", f"<p>{_esc(str(exc))}</p>", code=409)
    finally:
        await client.disconnect()
    return _page("Готово", "<h1>Telegram подключён</h1>"
                 "<p>Закройте вкладку и обновите состояние подключения в пульте.</p>")
