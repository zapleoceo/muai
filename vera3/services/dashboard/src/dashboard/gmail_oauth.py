"""Gmail OAuth re-connect — встроен в дашборд.

/api/gmail/start    — owner-only, редирект на Google (`google_consent.start_consent`)
/api/gmail/oauth/callback — сессия владельца, PKCE и одноразовый state, затем обмен и запись

Обмен и сохранение — `gmail_oauth_service`, SQL — `gmail_oauth_repo`; здесь
разбор запроса и страницы ответа.
"""
from __future__ import annotations

from html import escape as _esc

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dashboard import calendar_oauth
from dashboard import google_consent as consent
from dashboard.auth import COOKIE_NAME, require_owner
from dashboard.console import secrets_repo
from dashboard.gmail_oauth_repo import CONSENT
from dashboard.gmail_oauth_service import (
    GmailOAuthOutcome,
    complete_gmail_oauth,
    gmail_oauth_configured,
    gmail_scope_for,
    gmail_scopes,
)
from dashboard.ui.shell import standalone_html

router = APIRouter()
router.add_api_route("/api/calendar/start", calendar_oauth.calendar_start, methods=["GET"])


def _page(title: str, body_html: str, *, code: int = 200) -> HTMLResponse:
    return HTMLResponse(standalone_html(title, body_html), status_code=code, headers=consent.HEADERS)


_KEPT = "<p>Доступ не изменён: Вера читает почту по-прежнему.</p>"
_CONSOLE = "<p>Вернитесь в пульт: Офис → Коннекторы → Gmail.</p>"


def _stale() -> HTMLResponse:
    return _page("Вход устарел", "<h1 class='err'>Этот вход уже не действует</h1>"
                 "<p>Ссылка устарела, использована или начат другой вход.</p>" + _KEPT + _CONSOLE, code=403)


def _outcome_page(outcome: GmailOAuthOutcome) -> HTMLResponse:
    if outcome.kind == "exchange_failed":
        return _page("Ошибка", f"<h1 class='err'>❌ обмен кода: {outcome.status}</h1>"
                     f"<pre>{_esc(outcome.detail)}</pre>", code=400)
    if outcome.kind == "no_refresh_token":
        return _page("Ошибка",
                     "<h1 class='err'>❌ нет refresh_token</h1>"
                     "<p>Отзови доступ в Google и попробуй снова "
                     "(нужен prompt=consent).</p>", code=400)
    if outcome.kind == "no_gmail_scope":
        return _page("Неполный доступ",
                     "<h1 class='err'>⚠️ Не выдан доступ к Gmail</h1>"
                     "<p>На экране Google не отмечен доступ к письмам.</p>" + _KEPT +
                     "<p>Нажмите «Переподключить» в пульте ещё раз и <b>отметьте все галочки</b>.</p>"
                     + _CONSOLE, code=400)
    if outcome.kind == "wrong_mailbox":
        expected = (f"<p>Нужен ящик <span class='email'>{_esc(outcome.detail)}</span>.</p>"
                    if outcome.detail else "")
        return _page("Другой ящик", "<h1 class='err'>Выбран другой ящик</h1>"
                     + expected + _KEPT + _CONSOLE, code=400)
    if outcome.kind == "work_mailbox":
        return _page("Рабочий ящик", "<h1 class='err'>Это рабочий ящик IT STEP</h1>"
                     "<p>Право помечать письма ему не нужно.</p>" + _KEPT + _CONSOLE, code=400)
    if outcome.kind == "google_unavailable":
        return _page("Google недоступен", "<h1 class='err'>Google не ответил</h1>"
                     + _KEPT + "<p>Повторите позже.</p>" + _CONSOLE, code=502)
    if outcome.kind == "userinfo_failed":
        return _page("Ошибка", "<h1 class='err'>Google не подтвердил адрес ящика</h1>"
                     + _KEPT + _CONSOLE, code=400)
    if outcome.kind == "superseded":
        return _stale()
    return _page("Готово",
                 f"<h1>✓</h1><p>Переподключён <span class='email'>{_esc(outcome.detail)}</span></p>"
                 "<p>Вкладку можно закрыть. В пульте нажмите «Обновить статус».</p>")


@router.get("/api/gmail/start")
async def gmail_start(request: Request, mailbox: int = 0):
    require_owner(request, request.cookies.get(COOKIE_NAME))  # raises 401
    if not gmail_oauth_configured():
        return _page("Ошибка", "<h1 class='err'>GMAIL_CLIENT_ID/SECRET не заданы</h1>",
                     code=500)
    scope = await gmail_scope_for(mailbox)
    if scope is None:
        return _page("Ошибка", "<h1 class='err'>Такого ящика нет</h1>" + _CONSOLE, code=404)
    return consent.start_consent(consent.GMAIL, gmail_scopes(scope),
                                 await secrets_repo.generation(CONSENT), mailbox)


@router.get("/api/gmail/oauth/callback")
async def gmail_callback(request: Request):
    qp = request.query_params
    if qp.get("state", "").startswith(consent.CALENDAR + ":"):
        return await calendar_oauth.calendar_callback(request)
    granted = consent.read_consent(request, consent.GMAIL)
    # Поколение меняется до обмена кода: этот state больше не примут, чем бы вход ни кончился.
    if granted is None or not await secrets_repo.clear_if(CONSENT, granted.generation):
        return _stale()
    if qp.get("error") or not qp.get("code"):
        response = _page("Доступ не выдан", "<h1>Доступ не выдан</h1>" + _KEPT + _CONSOLE, code=400)
    else:
        response = _outcome_page(await complete_gmail_oauth(qp["code"], granted))
    consent.forget_consent(response, consent.GMAIL)
    return response
