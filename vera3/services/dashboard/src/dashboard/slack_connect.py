"""Подключение Slack из дашборда — токен вводится здесь, а не правкой .env.

Токен проверяется ДО сохранения: `auth.test` подтверждает, что он живой, и
заодно отдаёт воркспейс и имя владельца — иначе опечатка молча легла бы в БД,
а поллер раз в десять минут писал бы «нет доступа» в лог контейнера.

Токен не логируется никогда и в HTML не возвращается. В БД идёт зашифрованным
(`crypto.encrypt`), как сессии telegram и instagram.

/api/slack/start  (GET)  — owner-only, форма с инструкцией
/api/slack/start  (POST) — проверить, сохранить, вернуть на страницу источника
"""
from __future__ import annotations

import logging
from html import escape

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_sources import SlackAuthRow

from dashboard.auth import COOKIE_NAME, require_owner
from dashboard.csrf import same_origin_or_403
from dashboard.ui.shell import standalone_html

log = logging.getLogger(__name__)
router = APIRouter()

AUTH_TEST_URL = "https://slack.com/api/auth.test"
#: чего не хватает чаще всего — переводим код Slack в понятную причину.
_REASONS = {
    "invalid_auth": "токен не принят — проверь, что скопирован целиком",
    "not_authed": "токен пустой или не тот",
    "token_revoked": "токен отозван в Slack",
    "token_expired": "срок действия токена истёк",
    "account_inactive": "аккаунт в этом воркспейсе отключён",
    "missing_scope": "у токена не хватает прав — переустанови приложение",
}


async def verify(token: str) -> tuple[dict, str | None]:
    """→ (ответ auth.test, причина отказа). Причина None — токен живой."""
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(AUTH_TEST_URL,
                             headers={"Authorization": f"Bearer {token}"})
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        return {}, f"Slack не ответил: {type(e).__name__}"
    if not isinstance(data, dict):
        return {}, "Slack ответил не по форме"
    if data.get("ok"):
        return data, None
    # код — из чужого ответа: в HTML уходит только экранированным (`slack_start`), длина ограничена
    code = str(data.get("error") or "unknown")[:200]
    return {}, _REASONS.get(code, f"Slack ответил: {code}")


async def save_token(token: str, who: dict) -> None:
    """Upsert по воркспейсу: повторное подключение обновляет строку, а не
    плодит вторую. Курсоры каналов при этом целы — история не поедет заново."""
    team_id = str(who.get("team_id") or "unknown")
    async with get_session() as s:
        row = (await s.execute(
            select(SlackAuthRow).where(SlackAuthRow.team_id == team_id)
        )).scalar_one_or_none()
        if row is None:
            row = SlackAuthRow(team_id=team_id, token_enc=encrypt(token))
            s.add(row)
        else:
            row.token_enc = encrypt(token)
        row.team_name = str(who.get("team") or "")[:255]
        row.user_id = str(who.get("user_id") or "")
        row.username = str(who.get("user") or "")[:255]
        row.is_active = True
        row.last_error = None


def _page(body: str, *, code: int = 200) -> HTMLResponse:
    return HTMLResponse(standalone_html("Подключить Slack", body), status_code=code)


_FORM = """
<h1>💬 Подключить Slack</h1>
<p class="mute">Нужен <b>пользовательский</b> токен (<code>xoxp-</code>), не бот:
Вера должна видеть то, что видишь ты, включая личку и приватные каналы.</p>
<ol>
  <li><a href="https://api.slack.com/apps" target="_blank" rel="noopener">api.slack.com/apps</a>
      → приложение своего воркспейса. Публиковать его не надо: у внутренних
      приложений лимит запросов в разы выше.</li>
  <li><b>OAuth &amp; Permissions</b> → <b>User Token Scopes</b>:
      <code>channels:history</code> <code>channels:read</code>
      <code>groups:history</code> <code>groups:read</code>
      <code>im:history</code> <code>im:read</code>
      <code>mpim:history</code> <code>mpim:read</code>
      <code>users:read</code> <code>users:read.email</code>
      <code>reactions:read</code> <code>files:read</code></li>
  <li><b>Install to Workspace</b> → скопируй <b>User OAuth Token</b>.</li>
</ol>
{error}
<form method="post" action="/api/slack/start">
  <label>User OAuth Token</label>
  <input name="token" type="password" required autocomplete="off"
         placeholder="xoxp-…" spellcheck="false">
  <button type="submit">Проверить и подключить</button>
</form>
<p class="mute" style="margin-top:18px">Токен проверяется до сохранения и
хранится в базе зашифрованным. <a href="/sources/slack">← к источнику</a></p>
"""


@router.get("/api/slack/start", response_class=HTMLResponse)
async def slack_start_form(request: Request):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    return _page(_FORM.format(error=""))


@router.post("/api/slack/start")
async def slack_start(request: Request, token: str = Form(...)):
    require_owner(request, request.cookies.get(COOKIE_NAME))
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    token = token.strip()

    who, reason = await verify(token)
    if reason is not None:
        # Причина отказа в HTML — да, сам токен — никогда. В причине код ошибки из ответа Slack: только экранированным.
        log.warning("slack connect отклонён: %r", reason)
        return _page(_FORM.format(error=f'<div class="err">{escape(reason)}</div>'), code=400)

    await save_token(token, who)
    log.info("slack подключён: %s / %s", who.get("team"), who.get("user"))
    return RedirectResponse("/sources/slack", status_code=303)
