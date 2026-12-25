"""Вход через Telegram: подпись действует один раз, открытые сессии и обновление страницы работают."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest
from console_kit import console_app, console_token
from dashboard import auth
from dashboard.app import app as dashboard_app
from dashboard.console import direct_login, session, sso_repo
from sqlalchemy import select, text
from vera_shared.db.models_console import TelegramLoginRedemptionRow

pytestmark = pytest.mark.asyncio
HOST = "my.zapleo.com"
NONCE = "nonce-of-this-browser"
DASHBOARD, CONSOLE = "dashboard", "console"
COOKIE = {DASHBOARD: auth.COOKIE_NAME, CONSOLE: session.CONSOLE_COOKIE}
both = pytest.mark.parametrize("door", [DASHBOARD, CONSOLE])


@pytest.fixture(autouse=True)
def direct_host(monkeypatch):
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", HOST)


def signed(user_id: int = auth.OWNER_ID, age: int = 0) -> dict[str, str]:
    fields = {"id": str(user_id), "first_name": "Owner", "auth_date": str(int(time.time()) - age)}
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    key = hashlib.sha256(auth.BOT_TOKEN.encode()).digest()
    return {**fields, "hash": hmac.new(key, check.encode(), hashlib.sha256).hexdigest()}


def browser(door: str, **cookies: str) -> httpx.AsyncClient:
    app = dashboard_app if door == DASHBOARD else console_app()
    if door == CONSOLE:
        cookies = {direct_login.TG_NONCE_COOKIE: NONCE, **cookies}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"https://{HOST}", cookies=cookies)


async def enter(b: httpx.AsyncClient, door: str, fields: dict[str, str]) -> httpx.Response:
    if door == DASHBOARD:
        return await b.get(f"/api/tg_login?{urlencode(fields)}")
    return await b.get(f"/console/auth/tg?{urlencode({**fields, 'state': session.state_of(NONCE)})}")


async def fresh(door: str, fields: dict[str, str], **cookies: str) -> httpx.Response:
    async with browser(door, **cookies) as b:
        return await enter(b, door, fields)


def opened(reply: httpx.Response, door: str) -> bool:
    return reply.status_code == 303 and f"{COOKIE[door]}=" in reply.headers.get("set-cookie", "")


@both
async def test_a_used_signature_opens_no_second_session(sqlite_db, door):
    fields = signed()
    assert opened(await fresh(door, fields), door)
    again = await fresh(door, fields)
    assert again.status_code == 403 and "set-cookie" not in again.headers


async def test_a_signature_is_shared_by_both_logins(sqlite_db):
    fields = signed()
    assert opened(await fresh(DASHBOARD, fields), DASHBOARD)
    assert (await fresh(CONSOLE, fields)).status_code == 403


@both
async def test_parallel_requests_with_one_signature_open_one_session(sqlite_db, door):
    fields = signed()
    replies = await asyncio.gather(*(fresh(door, fields) for _ in range(6)))
    assert sum(opened(r, door) for r in replies) == 1
    assert sorted(r.status_code for r in replies) == [303] + [403] * 5


@both
async def test_two_simultaneous_logins_both_open(sqlite_db, door):
    """Телефон и ноутбук одновременно: подписи разные, входят оба."""
    replies = await asyncio.gather(fresh(door, signed()), fresh(door, signed(age=1)))
    assert all(opened(r, door) for r in replies)


@both
@pytest.mark.parametrize("later", [0, auth.WIDGET_AUTH_TTL_S + 60], ids=["at-once", "after-the-window"])
async def test_reload_after_login_uses_the_open_session(sqlite_db, monkeypatch, door, later):
    async with browser(door) as b:
        fields = signed()
        assert opened(await enter(b, door, fields), door)
        now = time.time()
        monkeypatch.setattr(auth.time, "time", lambda: now + later)
        for _ in range(2):
            again = await enter(b, door, fields)
            assert (again.status_code, again.headers["location"]) == (303, "/")
            assert "set-cookie" not in again.headers


@both
async def test_a_new_signature_renews_an_open_session(sqlite_db, door):
    open_session = auth.issue_session()[0] if door == DASHBOARD else console_token()
    assert opened(await fresh(door, signed(), **{COOKIE[door]: open_session}), door)


async def test_a_logged_out_console_session_does_not_come_back(sqlite_db):
    async with browser(CONSOLE) as b:
        fields = signed()
        await enter(b, CONSOLE, fields)
        token = b.cookies[session.CONSOLE_COOKIE]
    await session.revoke(token)
    again = await fresh(CONSOLE, fields, **{session.CONSOLE_COOKIE: token})
    assert again.status_code == 403 and "set-cookie" not in again.headers


@both
async def test_without_the_table_login_is_refused_and_open_sessions_live(sqlite_db, door):
    async with sqlite_db() as s:
        await s.execute(text("DROP TABLE telegram_login_redemptions"))
    refused = await fresh(door, signed())
    assert refused.status_code == 503 and "set-cookie" not in refused.headers
    open_session = auth.issue_session()[0] if door == DASHBOARD else console_token()
    assert (await fresh(door, signed(), **{COOKIE[door]: open_session})).headers["location"] == "/"


@both
async def test_refused_signatures_are_not_stored(sqlite_db, door):
    for fields in (signed(auth.OWNER_ID + 1), {**signed(), "hash": "0" * 64}, signed(age=600)):
        assert (await fresh(door, fields)).status_code == 403
    async with sqlite_db() as s:
        assert (await s.scalars(select(TelegramLoginRedemptionRow))).all() == []


async def test_old_records_are_removed_and_recent_ones_stay(sqlite_db):
    now = sso_repo.utc_naive_now()
    async with sqlite_db() as s:
        s.add(TelegramLoginRedemptionRow(signature_sha256="old", redeemed_at=now - sso_repo.KEEP - timedelta(minutes=1)))
        s.add(TelegramLoginRedemptionRow(signature_sha256="recent", redeemed_at=now - timedelta(minutes=10)))
    assert await sso_repo.redeem_signature("new")
    async with sqlite_db() as s:
        kept = set((await s.scalars(select(TelegramLoginRedemptionRow.signature_sha256))).all())
    assert kept == {"recent", hashlib.sha256(b"new").hexdigest()}
    assert sso_repo.KEEP.total_seconds() > auth.WIDGET_AUTH_TTL_S


PAGE = {"accept": "text/html,application/xhtml+xml"}


async def test_a_browser_sees_a_page_and_the_api_keeps_json(sqlite_db):
    fields = signed()
    await fresh(CONSOLE, fields)
    api = await fresh(CONSOLE, fields)
    assert (api.status_code, api.json()) == (403, {"error": "login already used"})
    async with browser(CONSOLE) as b:
        b.headers.update(PAGE)
        hop = await enter(b, CONSOLE, fields)
        assert (hop.status_code, hop.headers["location"]) == (303, "refused") and "set-cookie" not in hop.headers
        page = await b.get("/console/auth/refused")
        assert page.status_code == 403 and auth.LOGIN_USED in page.text and 'href="../login"' in page.text
        stale = await enter(b, CONSOLE, signed(age=600))
        assert stale.status_code == 403 and "Войти ещё раз" in stale.text
        other = await b.get(f"/console/auth/tg?state={'a' * 64}")
        assert other.status_code == 403 and "в другой вкладке" in other.text


async def test_a_parallel_request_of_the_same_browser_ends_at_home(sqlite_db):
    """Второй запрос ушёл до cookie первого: отказ, но следующий шаг видит уже выданную сессию."""
    fields = signed()
    first = await fresh(CONSOLE, fields)
    async with browser(CONSOLE) as b:
        b.headers.update(PAGE)
        assert (await enter(b, CONSOLE, fields)).headers["location"] == "refused"
        b.cookies.set(session.CONSOLE_COOKIE, first.cookies[session.CONSOLE_COOKIE])
        home = await b.get("/console/auth/refused")
    assert (home.status_code, home.headers["location"]) == (303, "/") and "set-cookie" not in home.headers


async def test_unavailable_tables_show_a_page_with_a_retry(sqlite_db):
    async with sqlite_db() as s:
        await s.execute(text("DROP TABLE telegram_login_redemptions"))
        await s.execute(text("DROP TABLE console_revoked_sessions"))
    async with browser(CONSOLE) as b:
        b.headers.update(PAGE)
        replies = [await enter(b, CONSOLE, signed())]
        b.cookies.set(session.CONSOLE_COOKIE, console_token())
        replies += [await b.get("/console/auth/refused"), await b.get("/console/dashboard-login")]
    assert [r.status_code for r in replies] == [503] * 3
    assert all(auth.LOGIN_UNAVAILABLE in r.text for r in replies)
    assert 'href="login"' in replies[2].text and '"static/' in replies[2].text


async def test_the_dashboard_login_explains_a_used_signature(sqlite_db):
    fields = signed()
    await fresh(DASHBOARD, fields)
    assert auth.LOGIN_USED in (await fresh(DASHBOARD, fields)).text


async def test_the_pult_nginx_log_has_no_query():
    conf = (Path(__file__).parents[2] / "infra/nginx/my.zapleo.com.conf").read_text(encoding="utf-8")
    line = conf.split("log_format pult", 1)[1].split(";", 1)[0]
    assert "$uri" in line
    assert not [v for v in ("$request ", '$request"', "$request_uri", "args", "query_string", "referer") if v in line]
    assert conf.count("access_log /var/log/nginx/access.log pult;") == conf.count("server {") == 2
