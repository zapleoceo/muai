"""Вход коннектора хаба через браузер (OAuth): кнопка в Пульте и возврат с сервера входа.

Начатый вход лежит зашифрованным в `console_secrets`, привязан к сессии пульта, живёт десять
минут и гасится сменой поколения до обмена кода: второй раз тот же возврат не сработает.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import time
from dataclasses import asdict
from html import escape
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.hub import upstream_oauth as oauth
from vera_shared.hub.names import SEARCH_CONSOLE
from vera_shared.hub.repo_oauth import login_secret, save_grant
from vera_shared.hub.repo_upstreams import list_upstreams
from vera_shared.hub.secrets import HubKeyMissing, seal, unseal
from vera_shared.timeutil import utc_naive_now

from dashboard.console import secrets_repo
from dashboard.console.session import console_base_url
from dashboard.console.vera import hub_google_search
from dashboard.console.vera.gate import WRITE, section_router

router = section_router()
log = logging.getLogger(__name__)
LOGIN_TTL_S = 600
_STATE = re.compile(r"([1-9][0-9]{0,17})\.[A-Za-z0-9_-]{43}")
_START_ERRORS = {
    "unsupported": (422, "Сервер не поддерживает вход через браузер"),
    "issuer": (422, "Сервер входа не подтвердил свой адрес"),
    "client": (502, "Сервер не зарегистрировал Веру"),
    "registration_required": (422, "Meta отклонила автоматическую регистрацию Веры. "
                               "Нужен настроенный OAuth-клиент Meta; обратитесь к оператору. "
                               "Повторный вход без настройки клиента не поможет."),
    "search_console_client": (422, "Оператор ещё не настроил отдельный OAuth-клиент Search Console."),
    "search_console_property": (422, "Укажите точный адрес свойства Search Console."),
}
UNAVAILABLE = (502, "Сервер входа не отвечает. Повторите позже")


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int = Field(ge=1, lt=10**18)
    meta_app_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,31}$")


def redirect_uri() -> str:
    return f"{console_base_url()}/api/vera/hub/oauth/callback"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(trust_env=False, follow_redirects=False)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def _stored(name: str) -> tuple[int, dict[str, Any]]:
    generation, sealed, _ = await secrets_repo.secret_snapshot(name)
    try:
        return generation, json.loads(unseal(sealed)) if sealed else {}
    except InvalidToken:  # ключ хаба сменили: прежняя регистрация не читается, заведём новую
        return generation, {}


async def _store(name: str, generation: int, value: dict[str, Any]) -> bool:
    return await secrets_repo.write_if(name, seal(json.dumps(value)), utc_naive_now(), generation)


@router.post("/hub/oauth/start", dependencies=WRITE)
async def vera_hub_login(body: LoginBody, request: Request) -> dict[str, str]:
    row = next((u for u in await list_upstreams() if u.id == body.id and u.auth_kind == "oauth"), None)
    if row is None:
        raise HTTPException(404, "Нет коннектора со входом через браузер")
    meta = oauth.is_meta_ads_target(row.url)
    if body.meta_app_id and not meta:
        raise HTTPException(422, "Meta App ID доступен только для официального сервера Meta Ads")
    name, back = login_secret(row.id), redirect_uri()
    google_search = f"{row.project}/{row.slug}" == SEARCH_CONSOLE
    try:
        generation, stored = await _stored(name)
        app_id = (body.meta_app_id or stored.get("meta_app_id")) if meta else None
        if google_search:
            server, client = hub_google_search.registration(row.url, back)
        else:
            client = stored.get("client") if meta or not stored.get("meta_app_id") else None
            async with _client() as http:
                if app_id:
                    server = await oauth.discover(http, row.url, meta_public=True)
                    client = oauth.meta_public_client(server, app_id, back)
                else:
                    server = await oauth.discover(http, row.url)
                    if not oauth.client_fits(client, server, back):
                        client = await oauth.register_client(http, server, back)
        state, verifier = f"{row.id}.{secrets.token_urlsafe(32)}", secrets.token_urlsafe(48)
        server_state = asdict(server)
        server_state.pop("registration_grants")  # Registration is complete; keep older callback workers compatible.
        pending = {"state": _digest(state), "verifier": verifier, "sid": request.state.console_sid,
                   "at": int(time.time()), "url": row.url, "server": server_state, "google_search": google_search}
        value: dict[str, Any] = {"client": client, "pending": pending}
        if app_id:
            value["meta_app_id"] = app_id
        saved = await _store(name, generation, value)
    except HubKeyMissing as error:
        raise HTTPException(503, "Ключ шифрования хаба не настроен") from error
    except oauth.OAuthError as error:
        log.warning("Hub login %s: start failed: %s stage=%s status=%s",
                    row.id, error.reason, error.stage, error.status)
        raise HTTPException(*_START_ERRORS.get(error.reason, UNAVAILABLE)) from error
    if not saved:
        raise HTTPException(409, "Вход уже начат в другой вкладке. Повторите")
    url = oauth.authorize_url(server, client, state, verifier)
    return {"url": hub_google_search.authorize_url(url) if google_search else url}


def _page(title: str, text: str, status: int) -> HTMLResponse:
    css = "../../../../static/css"
    return HTMLResponse(
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{escape(title)}</title><link rel="stylesheet" href="{css}/desk.css">'
        f'<link rel="stylesheet" href="{css}/glass.css"></head><body class="signin dark"><main>'
        f'<h1>{escape(title)}</h1><p>{escape(text)}</p>'
        f'<p><a href="{escape(console_base_url())}/#vera-hub-edit">В пульт</a></p></main></body></html>',
        status_code=status, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


STALE = ("Вход не выполнен", "Ссылка устарела или уже использована. Начните вход из Пульта заново.", 403)


def _expected(pending: dict[str, Any] | None, state: str, sid: str) -> bool:
    return bool(pending) and secrets.compare_digest(pending["state"], _digest(state)) \
        and secrets.compare_digest(pending["sid"], sid) and time.time() - pending["at"] <= LOGIN_TTL_S


def _done(asked: tuple[str, ...], grant: dict[str, Any]) -> HTMLResponse:
    granted = set(str(grant["scope"]).split())
    text = "Доступ получен, коннектор проверится в течение минуты. Вкладку можно закрыть."
    if missing := len(set(asked) - granted):
        text += (f" Сервер выдал не все права: {len(asked) - missing} из {len(asked)}. "
                 "Если нужны все, войдите ещё раз и выберите на странице сервиса полный набор.")
    if not grant["refresh"]:
        text += " Сервер не дал продлевать доступ, вход придётся повторять."
    return _page("Вход выполнен", text, 200)


@router.get("/hub/oauth/callback", include_in_schema=False)
async def vera_hub_login_return(request: Request) -> HTMLResponse:
    params = request.query_params
    state = params.get("state", "")
    if not (match := _STATE.fullmatch(state)):
        return _page(*STALE)
    upstream_id = int(match[1])
    name = login_secret(upstream_id)
    generation, stored = await _stored(name)
    pending = stored.pop("pending", None)
    if not _expected(pending, state, request.state.console_sid) \
            or not await _store(name, generation, stored):
        return _page(*STALE)
    fields = pending["server"]
    server = oauth.AuthServer(**{**fields, "scopes": tuple(fields["scopes"])})
    issuer = params.get("iss")
    if issuer != server.issuer and (issuer is not None or server.iss_required):
        log.warning("Hub login %s: issuer mismatch", upstream_id)
        return _page("Вход не выполнен", "Ответ пришёл не от того сервера входа.", 403)
    code = params.get("code")
    if params.get("error") or not code:
        denied = params.get("error") == "access_denied"
        return _page("Вход не выполнен", "Вы не дали доступ. Коннектор не изменён." if denied
                     else "Сервер входа не дал доступ. Коннектор не изменён.", 400)
    try:
        async with _client() as http:
            grant = await oauth.exchange_code(http, server, stored["client"], code, pending["verifier"])
            if pending.get("google_search"):
                grant = {**grant, "issuer": server.issuer, "search_console_url": pending["url"]}
                await hub_google_search.verify_property(http, pending["url"], grant)
    except oauth.OAuthError as error:
        log.warning("Hub login %s: exchange failed: %s", upstream_id, error.reason)
        if error.reason == "scope":
            return _page("Вход не выполнен", "Meta не подтвердила доступ только для чтения. Коннектор не изменён.", 422)
        if error.reason == "client" and not stored.get("meta_app_id"):
            await secrets_repo.clear_if(name, generation + 1)  # следующая попытка зарегистрирует клиента заново
        if error.reason == "search_console_grant":
            return _page("Вход не выполнен", "Google не выдал отдельное право чтения с продлением.", 422)
        if error.reason == "search_console_property":
            return _page("Вход не выполнен", "Этот аккаунт не подтвердил доступ к выбранному свойству.", 422)
        return _page("Вход не выполнен", "Сервер входа не подтвердил доступ. Начните вход заново.", 502)
    scoped_login = pending.get("google_search") or oauth.is_meta_ads_target(pending["url"])
    login_generation = generation + 1 if scoped_login else None
    if not await save_grant(upstream_id, pending["url"], grant, login_generation=login_generation):
        return _page("Вход не выполнен", "Настройки коннектора изменились. Начните вход заново.", 409)
    return _done(server.scopes, grant)
