"""Отключение источника — один общий маршрут на все источники.

Отдельного эндпоинта на источник нет: гашение строки одинаково у всех, а что
именно гасить, знает `source_state`. Так же и подключение остаётся своим у
каждого (OAuth у gmail, код у telegram, пароль у instagram, токен у slack) —
там флоу действительно разные.

GET  /api/sources/{key}/disconnect — подтверждение: что именно погаснет
POST /api/sources/{key}/disconnect — погасить

Подтверждение обязательно: отключение останавливает приём событий, и делать это
одним кликом по ссылке нельзя. Секрет при этом НЕ удаляется — гасится строка,
поэтому шаг обратим.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from dashboard.auth import COOKIE_NAME, is_owner_session, require_owner
from dashboard.console import direct_login
from dashboard.csrf import same_origin_or_403
from dashboard.render import esc
from dashboard.source_registry import resolve_source
from dashboard.source_state import can_disconnect, disconnect, state_of
from dashboard.ui.icons import source_icon
from dashboard.ui.shell import standalone_html

log = logging.getLogger(__name__)
router = APIRouter()


def _page(body: str, *, code: int = 200) -> HTMLResponse:
    return HTMLResponse(standalone_html("Отключить источник", body), status_code=code)


@router.get("/sources/telegram/connect/{slot}")
async def telegram_connect(slot: str, request: Request):
    target = f"/sources/telegram/connect/{slot}"
    if direct_login.safe_next(target) != target:
        return HTMLResponse("Неизвестный аккаунт", status_code=404)
    return _connect(request, target, f"/api/telegram/start?slot={slot}", "Telegram")


@router.get("/sources/gmail/connect/{mailbox}")
async def gmail_connect(mailbox: str, request: Request):
    """Переподключить один ящик: вход в другой ящик не примет `complete_gmail_oauth`."""
    target = f"/sources/gmail/connect/{mailbox}"
    if direct_login.safe_next(target) != target:
        return HTMLResponse("Неизвестный ящик", status_code=404)
    return _connect(request, target, f"/api/gmail/start?mailbox={mailbox}", "Gmail")


@router.get("/sources/{key}/connect")
async def connector_start(key: str, request: Request):
    """Вход из пульта только по адресу из каталога и с отдельной сессией дашборда."""
    if key == "calendar":  # отдельное разрешение хаба, без фонового сбора событий
        return _connect(request, "/sources/calendar/connect", "/api/calendar/start", "Google Календаря")
    src = resolve_source(key)
    if not src.connect_url:
        return HTMLResponse("Нет формы подключения", status_code=404)
    return _connect(request, f"/sources/{src.key}/connect", src.connect_url, src.title)


def _connect(request: Request, target: str, destination: str, title: str):
    if not is_owner_session(request.cookies.get(COOKIE_NAME)):
        login_href = (direct_login.dashboard_login_url(target)
                      if direct_login.login_hosts() else "/login")
        return HTMLResponse(standalone_html("Вход в дашборд", f"""
          <h1>Подключение {esc(title)}</h1>
          <p>Войдите в дашборд Веры в новой вкладке. Вернитесь сюда и нажмите «Продолжить».</p>
          <a href="{esc(login_href)}" target="_blank" rel="noreferrer">Войти в дашборд</a>
          <a href="{esc(target)}">Продолжить</a>
        """), headers={"Cache-Control": "no-store"})
    return RedirectResponse(destination, status_code=303, headers={"Cache-Control": "no-store"})


@router.get("/api/sources/{key}/disconnect", response_class=HTMLResponse)
async def disconnect_confirm(key: str, request: Request):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    src = resolve_source(key)
    title = f"{source_icon(src.key)} {esc(src.title)}"
    back = f"/sources/{esc(key)}"
    if not can_disconnect(key):
        return _page(
            f'<h1>{title}</h1><p class="muted">Этот источник из '
            f'дашборда не отключается: секрета в базе у него нет.</p>'
            f'<p><a href="{back}">← к источнику</a></p>', code=400)

    state = await state_of(key)
    if not state.connected:
        return RedirectResponse(f"/sources/{key}", status_code=303)

    return _page(f"""
      <h1>Отключить {title}?</h1>
      <p class="muted">Сейчас подключено: <strong>{esc(state.label)}</strong>.<br>
      {esc(state.affects or "приём событий остановится")}.</p>
      <p class="muted">Уже собранные события <strong>останутся</strong> — отключение
      останавливает приём, а не стирает память. Секрет из базы не удаляется,
      поэтому шаг обратим.</p>
      <form method="post" action="/api/sources/{esc(key)}/disconnect" class="inline">
        <button type="submit" class="danger-solid">Отключить</button>
        <a href="{back}">отмена</a>
      </form>
    """)


@router.post("/api/sources/{key}/disconnect")
async def disconnect_apply(key: str, request: Request):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    if not can_disconnect(key):
        return RedirectResponse(f"/sources/{key}", status_code=303)
    stopped = await disconnect(key)
    log.info("источник %s отключён из дашборда (погашено строк: %d)", key, stopped)
    return RedirectResponse(f"/sources#open={key}", status_code=303)
