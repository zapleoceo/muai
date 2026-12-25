"""Вход в пульт: код с дашборда, привязка к nonce, сроки, ротация и выход."""
from __future__ import annotations

import asyncio
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from console_kit import BASE, client, console_app, console_token
from dashboard.app import app as dashboard_app
from dashboard.auth import (
    COOKIE_NAME,
    LOGIN_UNAVAILABLE,
    LOGIN_USED,
    issue_session,
    sign,
)
from dashboard.console import session
from dashboard.console.pages import STATIC_VERSION
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
SAME = {"origin": "https://testserver"}


def browser(application, **cookies: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=application),
                             base_url="https://testserver", cookies=cookies)


def query(url: str, name: str) -> str:
    return parse_qs(urlsplit(url).query)[name][0]


def redeem(b: httpx.AsyncClient, code: str, headers: dict | None = None):
    return b.post("/console/auth/callback", json={"code": code}, headers=headers or SAME)


async def test_full_sso_handoff_opens_a_console_session(sqlite_db):
    async with browser(dashboard_app) as b:
        start = await b.get("/console/login")
        state = query(start.headers["location"], "state")
        assert start.headers["location"].startswith("https://dima.veranda.my/console-sso?")

        anonymous = await b.get(f"/console-sso?state={state}")
        assert anonymous.headers["location"] == "/login"
        assert b.cookies[session.SSO_STATE_COOKIE] == state

        b.cookies.set(COOKIE_NAME, issue_session()[0], domain="testserver.local")
        back = await b.get(f"/console-sso?state={state}")
        callback = urlsplit(back.headers["location"])
        assert callback.netloc == "my.zapleo.com" and callback.path == "/auth/callback"

        assert callback.query == "" and callback.fragment.startswith("code=")
        page = await b.get("/console/auth/callback")
        assert f"static/{STATIC_VERSION}/js/callback.js" in page.text
        done = await redeem(b, callback.fragment.removeprefix("code="))
        assert done.status_code == 200
        assert session.session_times(b.cookies[session.CONSOLE_COOKIE]) is not None
        assert session.NONCE_COOKIE not in b.cookies


async def test_telegram_login_returns_to_console_only_for_hex_state(sqlite_db, monkeypatch):
    from dashboard import auth_routes
    monkeypatch.setattr(auth_routes, "verify_telegram_auth", lambda data: auth_routes.OWNER_ID)
    state = "a" * 64
    async with browser(dashboard_app, **{session.SSO_STATE_COOKIE: state}) as b:
        ok = await b.get("/api/tg_login?id=1&hash=one&auth_date=9999999999")
    assert ok.headers["location"] == f"/console-sso?state={state}"
    async with browser(dashboard_app, **{session.SSO_STATE_COOKIE: "//evil.example"}) as b:
        bad = await b.get("/api/tg_login?id=1&hash=two&auth_date=9999999999")
    assert bad.headers["location"] == "/"


async def test_callback_rejects_foreign_nonce_and_stale_code(sqlite_db, monkeypatch):
    app = console_app()
    code = session.issue_code(session.state_of("mine"), "0" * 64, 1)
    async with browser(app, **{session.NONCE_COOKIE: "other"}) as b:
        assert (await redeem(b, code)).status_code == 403
    async with browser(app) as b:
        assert (await redeem(b, code)).status_code == 403
    async with browser(app, **{session.NONCE_COOKIE: "mine"}) as b:
        foreign = await redeem(b, code, headers={"origin": "https://evil.example"})
    assert foreign.status_code == 403 and "set-cookie" not in foreign.headers

    later = time.time() + session.CODE_TTL_S + 5
    monkeypatch.setattr(session.time, "time", lambda: later)
    assert not session.code_login(code, "mine")


async def test_one_code_opens_at_most_one_session_even_in_parallel(sqlite_db):
    app = console_app()
    code = session.issue_code(session.state_of("mine"), "0" * 64, 1)

    async def attempt() -> httpx.Response:
        async with browser(app, **{session.NONCE_COOKIE: "mine"}) as b:
            return await redeem(b, code)

    replies = await asyncio.gather(*(attempt() for _ in range(8)))
    opened = [r for r in replies if session.CONSOLE_COOKIE in r.headers.get("set-cookie", "")]
    assert len(opened) == 1 and sorted(r.status_code for r in replies) == [200] + [403] * 7
    assert (await attempt()).status_code == 403


async def test_missing_redemption_table_refuses_login(sqlite_db):
    async with sqlite_db() as s:
        await s.execute(text("DROP TABLE console_sso_redemptions"))
    async with browser(console_app(), **{session.NONCE_COOKIE: "mine"}) as b:
        reply = await redeem(b, session.issue_code(session.state_of("mine"), "0" * 64, 1))
    assert reply.status_code == 503 and "set-cookie" not in reply.headers


@pytest.mark.parametrize("claims", [
    "sso:169510539:{state}:soon", "sso:169510539:{state}:", "sso:169510539:{state}:-1",
    "sso:169510539:{state}:99999999999999999999", "sso:169510539:{state}:9999999999",
    "sso:x:{state}:1700000000", "sso:169510539:short:1700000000", "sso",
])
async def test_signed_but_malformed_claims_are_refused_not_500(claims):
    code = sign(claims.format(state=session.state_of("mine")) + ":" + "0" * 64 + ":1")
    async with browser(console_app(), **{session.NONCE_COOKIE: "mine"}) as b:
        assert (await redeem(b, code)).status_code == 403


@pytest.mark.parametrize("body", [{}, {"code": ""}, {"code": "x" * 600}, {"code": 7}, []])
async def test_garbage_callback_bodies_are_4xx(body):
    async with browser(console_app(), **{session.NONCE_COOKIE: "mine"}) as b:
        reply = await b.post("/console/auth/callback", json=body, headers=SAME)
    assert 400 <= reply.status_code < 500


@pytest.mark.parametrize("claims", [
    "console:169510539:soon:later", "console:169510539::", "console:169510539:9999999999:1",
    "console:169510539:1700000000:9999999999",
])
async def test_malformed_session_claims_are_no_session(claims):
    assert session.session_times(sign(claims)) is None


async def test_every_private_reply_is_no_store_and_no_referrer():
    async with browser(dashboard_app) as b:
        replies = [
            await b.get("/console/"), await b.get("/console/login"),
            await b.get(f"/console-sso?state={'a' * 64}"), await b.get("/console-sso?state=bad"),
            await b.get("/console/auth/callback"), await redeem(b, "junk"),
            await b.get("/console/api/queue"), await b.get("/console/api/nothing"),
            await b.post("/console/logout", headers=SAME), await b.get("/api/tg_login"),
        ]
        public = await b.get("/console/static/js/main.js")
    for reply in replies:
        assert reply.headers["cache-control"] == "no-store", reply.url
        assert reply.headers["referrer-policy"] == "no-referrer", reply.url
    assert public.headers["cache-control"] == "no-cache"  # после деплоя не должен жить старый JS


async def test_sso_rejects_a_non_hex_state():
    async with browser(dashboard_app) as b:
        assert (await b.get("/console-sso?state=https://evil.example")).status_code == 400


async def test_dashboard_cookie_and_forged_token_are_not_console_sessions():
    assert session.session_times(issue_session()[0]) is None
    assert session.session_times("console:169510539:1:1.deadbeef") is None
    assert session.session_times(sign("console:1:1:1")) is None
    assert session.session_times("ж.ж") is None


async def test_session_expires_by_idle_and_absolute_age(monkeypatch):
    token = console_token()
    old = console_token(login_at=int(time.time()) - session.MAX_TTL_S - 5)
    assert session.session_times(token) is not None
    assert session.session_times(old) is None
    later = time.time() + session.IDLE_TTL_S + 5
    monkeypatch.setattr(session.time, "time", lambda: later)
    assert session.session_times(token) is None


async def test_old_token_is_rotated_keeping_the_login_time(sqlite_db, monkeypatch):
    login_at = int(time.time()) - 100
    token = console_token(login_at=login_at)
    later = time.time() + session.ROTATE_AFTER_S + 5
    monkeypatch.setattr(session.time, "time", lambda: later)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=console_app()),
                                 base_url=BASE, cookies={session.CONSOLE_COOKIE: token}) as b:
        response = await b.get("/console/api/guards")
    issued = response.headers["set-cookie"].split(";")[0].split("=", 1)[1]
    assert issued != token and session.session_times(issued)[0] == login_at


async def test_index_shows_login_until_signed_in_and_sets_csp(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as c:
        page = await c.get("/console/")
        assert "Войти через Telegram" in page.text
        assert "default-src 'self'" in page.headers["content-security-policy"]
        assert (await c.get("/console/api/queue")).status_code == 401
    async with client(app) as c:
        assert f"static/{STATIC_VERSION}/js/main.js" in (await c.get("/console/")).text
        assert (await c.get("/console/static/js/main.js")).status_code == 200


async def test_logout_needs_same_origin(sqlite_db):
    async with client(console_app()) as c:
        foreign = await c.post("/console/logout", headers={"origin": "https://evil.example"})
        assert foreign.status_code == 403
        out = await c.post("/console/logout")
    assert out.status_code == 200 and 'vera3_console=""' in out.headers["set-cookie"]


async def test_direct_login_is_off_by_default(monkeypatch):
    monkeypatch.delenv("CONSOLE_LOGIN_HOSTS", raising=False)
    async with browser(console_app(), **{}) as b:
        resp = await b.get("/console/login", headers={"host": "my.zapleo.com"})
        assert resp.headers["location"].startswith("https://dima.veranda.my/console-sso?")
        assert (await b.get("/console/auth/tg?id=1", headers={"host": "my.zapleo.com"})).status_code == 404


async def widget_attempt(b: httpx.AsyncClient, host: str = "my.zapleo.com") -> str:
    """Открывает страницу виджета и возвращает state из её data-auth-url."""
    page = await b.get("/console/login", headers={"host": host})
    assert page.status_code == 200 and "data-request-access" not in page.text
    return page.text.split("/auth/tg?state=")[1].split('"')[0]


async def test_direct_login_serves_widget_and_opens_session_only_on_listed_host(sqlite_db, monkeypatch):
    from dashboard.console import direct_login
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "my.zapleo.com")
    monkeypatch.setattr(direct_login, "verify_telegram_auth", lambda data: direct_login.OWNER_ID)
    host = {"host": "my.zapleo.com"}
    async with browser(console_app()) as b:
        state = await widget_attempt(b)
        page = await b.get("/console/login", headers=host)
        assert 'data-auth-url="https://my.zapleo.com/auth/tg?state=' in page.text
        assert "oauth.telegram.org" in page.headers["content-security-policy"]
        state = await widget_attempt(b)
        other = await b.get(f"/console/auth/tg?id=1&state={state}", headers={"host": "evil.example"})
        assert other.status_code == 404 and session.CONSOLE_COOKIE not in b.cookies
        ok = await b.get(f"/console/auth/tg?id=1&hash=one&auth_date=9999999999&state={state}", headers={"host": "my.zapleo.com:8443"})
        assert ok.status_code == 303 and ok.headers["location"] == "/"
        assert session.session_times(ok.cookies[session.CONSOLE_COOKIE]) is not None
        assert direct_login.TG_NONCE_COOKIE not in b.cookies


async def test_direct_login_binds_callback_to_this_browser_attempt(monkeypatch):
    from dashboard.console import direct_login
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "my.zapleo.com")
    monkeypatch.setattr(direct_login, "verify_telegram_auth", lambda data: direct_login.OWNER_ID)
    host = {"host": "my.zapleo.com"}
    app = console_app()
    async with browser(app) as victim:
        state = await widget_attempt(victim)
    async with browser(app) as other:
        assert (await other.get(f"/console/auth/tg?id=1&state={state}", headers=host)).status_code == 403
        await widget_attempt(other)
        assert (await other.get(f"/console/auth/tg?id=1&state={state}", headers=host)).status_code == 403
        assert (await other.get("/console/auth/tg?id=1", headers=host)).status_code == 403
        assert (await other.get("/console/auth/tg?id=1&state=zz", headers=host)).status_code == 403


async def test_direct_login_rejects_bad_signature_and_foreign_user(monkeypatch):
    from dashboard.console import direct_login
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "my.zapleo.com")
    host = {"host": "my.zapleo.com"}
    async with browser(console_app()) as b:
        state = await widget_attempt(b)
        monkeypatch.setattr(direct_login, "verify_telegram_auth", lambda data: None)
        assert (await b.get(f"/console/auth/tg?id=1&state={state}", headers=host)).status_code == 403
        monkeypatch.setattr(direct_login, "verify_telegram_auth", lambda data: direct_login.OWNER_ID + 1)
        denied = await b.get(f"/console/auth/tg?id=2&state={state}", headers=host)
    assert denied.status_code == 403 and session.CONSOLE_COOKIE not in denied.headers.get("set-cookie", "")


async def test_old_domain_only_points_to_console_when_direct_login_on(monkeypatch):
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "my.zapleo.com")
    async with browser(dashboard_app) as b:
        resp = await b.get(f"/console-sso?state={'a' * 64}")
        login = await b.get("/login")
    assert resp.headers["location"] == "https://my.zapleo.com/login"
    assert session.SSO_STATE_COOKIE not in resp.headers.get("set-cookie", "")
    assert login.headers["location"] == "https://my.zapleo.com/dashboard-login?next=/"


async def test_dashboard_session_comes_from_console_bridge_once(sqlite_db, monkeypatch):
    """/sources/.../connect и OAuth держатся на сессии дашборда: после /setdomain её даёт мост."""
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "my.zapleo.com")
    async with browser(console_app()) as anonymous:
        assert (await anonymous.get("/console/dashboard-login")).headers["location"] == "/"
    async with browser(console_app(), **{session.CONSOLE_COOKIE: console_token()}) as owner:
        hop = await owner.get("/console/dashboard-login?next=/sources/gmail/connect")
        bad = await owner.get("/console/dashboard-login?next=//evil.example")
    target = urlsplit(hop.headers["location"])
    assert f"{target.scheme}://{target.netloc}" == "https://dima.veranda.my" and target.path == "/dashboard-sso"
    assert query(hop.headers["location"], "next") == "/sources/gmail/connect"
    assert query(bad.headers["location"], "next") == "/"
    code = query(hop.headers["location"], "code")
    async with browser(dashboard_app) as b:
        done = await b.get(f"/dashboard-sso?code={code}&next=/sources/gmail/connect")
        assert done.headers["location"] == "/sources/gmail/connect"
        assert COOKIE_NAME in b.cookies
        # повтор в том же браузере: действующая сессия ведёт дальше, новая не выдаётся
        again = await b.get(f"/dashboard-sso?code={code}&next=/sources/gmail/connect")
        assert again.headers["location"] == "/sources/gmail/connect" and "set-cookie" not in again.headers
    async with browser(dashboard_app) as b:
        used = await b.get(f"/dashboard-sso?code={code}")
        assert used.status_code == 403 and LOGIN_USED in used.text and 'href="/login"' in used.text
        assert (await b.get("/dashboard-sso?code=junk")).status_code == 403
        forged = sign(f"sso:{session.OWNER_ID}:{'a' * 64}:{int(time.time())}")
        assert (await b.get(f"/dashboard-sso?code={forged}")).status_code == 403
        async with sqlite_db() as s:
            await s.execute(text("DROP TABLE console_sso_redemptions"))
        broken = await b.get(f"/dashboard-sso?code={code}")
        assert broken.status_code == 503 and LOGIN_UNAVAILABLE in broken.text
    async with browser(dashboard_app) as fresh:
        page = await fresh.get("/sources/telegram/connect")
    assert "dashboard-login?next=/sources/telegram/connect" in page.text


async def test_broker_usage_is_fetched_server_side_with_management_key(sqlite_db, monkeypatch):
    """Расход в пульте берёт сервер ключом управления, а не cookie Брокера в браузере."""
    import dashboard.console.broker_management as bm
    key = "ab" * 32
    monkeypatch.setenv("BROKER_MANAGEMENT_KEY", key)
    monkeypatch.setenv("BROKER_URL", "https://aib.zapleo.com")
    seen: list[httpx.Request] = []
    report = {"scope": "owner", "currency": "USD", "total": {}}

    def broker(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=report) if "bad" not in str(request.url) else httpx.Response(404)

    original = bm._client

    def mocked() -> httpx.AsyncClient:
        configured = original()  # проверка ключа и адреса настоящая
        return httpx.AsyncClient(base_url=str(configured.base_url), headers=configured.headers,
                                 transport=httpx.MockTransport(broker))

    monkeypatch.setattr(bm, "_client", mocked)
    async with client(console_app()) as c:
        ok = await c.get("/console/api/studio/broker/usage?from=2026-12-01&to=2026-12-08")
        assert ok.status_code == 200 and ok.json() == report, ok.text
        assert "no-store" in ok.headers["cache-control"]
        assert seen[0].url.path == "/management/usage" and seen[0].url.params["from"] == "2026-12-01"
        assert seen[0].headers["x-console-key"] == key and "cookie" not in seen[0].headers
        report["scope"] = "project"
        assert (await c.get("/console/api/studio/broker/usage")).status_code == 503
        assert (await c.get("/console/api/studio/broker/usage?from=junk")).status_code == 422
    async with client(console_app(), signed_in=False) as anon:
        assert (await anon.get("/console/api/studio/broker/usage")).status_code == 401
