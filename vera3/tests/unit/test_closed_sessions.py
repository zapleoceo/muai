"""Закрытие входов: выход, «Выйти везде», прежняя cookie, сбой базы, память процесса."""
from __future__ import annotations

import time
from datetime import timedelta

import httpx
import pytest
from console_kit import console_token
from dashboard import auth, closed_sessions, closed_sessions_repo
from dashboard.app import app
from dashboard.console import direct_login, session
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from test_telegram_login_once import NONCE, enter, signed
from vera_shared.db.models_console import ClosedSessionRow, ConsoleRevokedSessionRow
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
DASHBOARD, CONSOLE = "dashboard", "console"
COOKIE = {DASHBOARD: auth.COOKIE_NAME, CONSOLE: session.CONSOLE_COOKIE}
PAGE = {DASHBOARD: "/office/files", CONSOLE: "/console/api/prefs"}
OUT = {DASHBOARD: "/api/logout", CONSOLE: "/console/logout"}
OUT_ALL = {DASHBOARD: "/api/logout-all", CONSOLE: "/console/logout-all"}
SAME = {"origin": "https://testserver"}
both = pytest.mark.parametrize("door", [DASHBOARD, CONSOLE])


@pytest.fixture(autouse=True)
def files_page(monkeypatch):
    monkeypatch.setenv("OFFICE_DASHBOARD_FILE_UPLOADS", "1")


def token(door: str) -> str:
    return auth.issue_session()[0] if door == DASHBOARD else console_token()


async def call(door: str, cookie: str, path: str, method: str = "GET") -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver",
                                 cookies={COOKIE[door]: cookie}, headers=SAME) as c:
        return await c.request(method, path)


async def works(door: str, cookie: str) -> bool:
    status = (await call(door, cookie, PAGE[door])).status_code
    assert status in (200, 303, 401), status
    return status == 200


def fail_db(monkeypatch) -> None:
    async def fail(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("down"))
    monkeypatch.setattr(closed_sessions_repo, "find", fail)
    monkeypatch.setattr(closed_sessions_repo, "revoke", fail)
    monkeypatch.setattr(closed_sessions_repo, "admit", fail)


def count_queries(monkeypatch) -> list[str]:
    seen, real = [], closed_sessions_repo.find

    async def find(key, console_sid=""):
        seen.append(key)
        return await real(key, console_sid)
    monkeypatch.setattr(closed_sessions_repo, "find", find)
    return seen


@both
async def test_logout_closes_this_login_and_no_other(door):
    mine, other = token(door), token(door)
    assert mine != other and await works(door, mine)
    out = await call(door, mine, OUT[door], "POST")
    assert out.status_code in (200, 303) and f"{COOKIE[door]}=" in out.headers["set-cookie"]
    assert not await works(door, mine) and await works(door, other)
    closed_sessions.forget()  # перезапуск
    assert not await works(door, mine) and await works(door, other)


@both
async def test_logout_everywhere_closes_every_login_and_a_new_one_works(door):
    logins = [(d, token(d)) for d in (DASHBOARD, CONSOLE, DASHBOARD, CONSOLE)]
    out = await call(door, token(door), OUT_ALL[door], "POST")
    assert out.status_code in (200, 303) and f"{COOKIE[door]}=" in out.headers["set-cookie"]
    fresh = [(d, token(d)) for d in (DASHBOARD, CONSOLE)]  # в ту же секунду
    for restarted in (False, True):
        if restarted:
            closed_sessions.forget()
        assert [await works(*login) for login in logins] == [False] * 4
        assert [await works(*login) for login in fresh] == [True] * 2


async def test_a_cookie_issued_before_the_release_works_until_closed():
    issued = int(time.time()) - 20 * 24 * 3600
    old = auth.sign(f"owner:{auth.OWNER_ID}:{issued}")
    reply = await call(DASHBOARD, old, PAGE[DASHBOARD])
    assert reply.status_code == 200 and "set-cookie" not in reply.headers
    await call(CONSOLE, console_token(), OUT_ALL[CONSOLE], "POST")
    assert not await works(DASHBOARD, old)


async def test_the_new_cookie_keeps_the_format_the_previous_release_reads():
    payload = auth.read_signed(auth.issue_session()[0])
    kind, owner, issued = payload.split(":")
    assert kind == "owner" and int(owner) == auth.OWNER_ID and abs(int(issued) - time.time()) < 5


async def test_a_console_logout_saved_before_the_release_stays_closed(sqlite_db):
    cookie = console_token()
    async with sqlite_db() as s:
        s.add(ConsoleRevokedSessionRow(sid=session._claims(cookie)[0], revoked_at=utc_naive_now()))
    assert not await works(CONSOLE, cookie)


@both
async def test_a_database_failure_keeps_a_known_login_and_a_closed_one_closed(monkeypatch, door):
    known, closed, unknown = token(door), token(door), token(door)
    assert await works(door, known)
    await call(door, closed, OUT[door], "POST")
    monkeypatch.setattr(closed_sessions, "CACHE_S", 0)
    fail_db(monkeypatch)
    for _ in range(2):
        claims = await session.active_session(known) if door == CONSOLE else auth.is_owner_session(known)
        assert claims and (await call(door, known, PAGE[door])).status_code != 401
    assert not await works(door, closed)
    reply = await call(door, unknown, PAGE[door])
    assert reply.status_code == 503 and "set-cookie" not in reply.headers  # cookie цела, вход не сброшен


@both
async def test_logout_without_the_database_is_honest(monkeypatch, door):
    cookie, other = token(door), token(door)
    assert await works(door, cookie) and await works(door, other)
    with monkeypatch.context() as broken:
        fail_db(broken)
        everywhere = await call(door, cookie, OUT_ALL[door], "POST")
        assert everywhere.status_code == 503 and "set-cookie" not in everywhere.headers
        assert auth.LOGOUT_ALL_FAILED in (everywhere.json()["detail"] if door == CONSOLE else everywhere.text)
        out = await call(door, cookie, OUT[door], "POST")
        assert out.status_code == 503 and f"{COOKIE[door]}=" in out.headers["set-cookie"]
    assert not await works(door, cookie) and await works(door, other)


async def handoff(door: str, cookie: str) -> httpx.Request:
    """Запрос, которым код, выданный входом `door`, меняется на новый вход на другом сайте."""
    if door == CONSOLE:
        reply = await call(CONSOLE, cookie, "/console/dashboard-login")
        return httpx.Request("GET", "https://testserver/dashboard-sso?" + reply.headers["location"].split("?", 1)[1])
    reply = await call(DASHBOARD, cookie, f"/console-sso?state={session.state_of(NONCE)}")
    return httpx.Request("POST", "https://testserver/console/auth/callback", headers=SAME | {
        "cookie": f"{session.NONCE_COOKIE}={NONCE}"}, json={"code": reply.headers["location"].split("#code=")[1]})


async def exchange(request: httpx.Request) -> tuple[int, bool]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as c:
        reply = await c.send(request)
    cookies = reply.headers.get_list("set-cookie")
    return reply.status_code, any(c.startswith(f"{name}=") for c in cookies for name in COOKIE.values())


@both
async def test_a_handoff_code_opens_the_other_site_while_its_login_is_open(door):
    status, opened = await exchange(await handoff(door, token(door)))
    assert status in (200, 303) and opened


@both
@pytest.mark.parametrize("restarted", [False, True], ids=["same-process", "restarted"])
@pytest.mark.parametrize("paths", [OUT, OUT_ALL], ids=["logout", "everywhere"])
async def test_a_handoff_code_dies_with_the_login_that_issued_it(door, paths, restarted):
    cookie = token(door)
    request = await handoff(door, cookie)
    assert (await call(door, cookie, paths[door], "POST")).status_code in (200, 303)
    if restarted:
        closed_sessions.forget()
    assert await exchange(request) == (403, False)


@both
async def test_a_handoff_without_the_database_is_503(monkeypatch, door):
    request = await handoff(door, token(door))
    fail_db(monkeypatch)
    assert await exchange(request) == (503, False)


@both
@pytest.mark.parametrize("restarted", [False, True], ids=["same-process", "restarted"])
async def test_a_telegram_signature_from_before_logout_everywhere_is_refused(monkeypatch, door, restarted):
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "testserver")
    before = signed(age=1)
    await closed_sessions.close_all()
    if restarted:
        closed_sessions.forget()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver",
                                 cookies={direct_login.TG_NONCE_COOKIE: NONCE}) as c:
        refused = await enter(c, door, before)
        assert refused.status_code == 403 and "set-cookie" not in refused.headers
        fresh = await enter(c, door, signed(age=-2))
        assert fresh.status_code == 303 and f"{COOKIE[door]}=" in fresh.headers["set-cookie"]


@both
async def test_a_code_taken_while_everything_is_closing_is_refused(monkeypatch, door):
    """Граница выбрана, запись идёт, секунда сменилась: код выдан ещё открытым входом, но он уже закрывается."""
    cookie, real, late = token(door), closed_sessions_repo.revoke, []

    async def slow(key, at=utc_naive_now, console_sid=""):
        boundary = at()
        now = time.time()
        with monkeypatch.context() as clock:
            clock.setattr(time, "time", lambda: now + 2)
            late.append(await handoff(door, cookie))
        return await real(key, lambda: boundary, console_sid)
    monkeypatch.setattr(closed_sessions_repo, "revoke", slow)
    await closed_sessions.close_all()
    assert await exchange(late[0]) == (403, False)


@both
async def test_an_old_telegram_signature_says_how_long_to_wait(monkeypatch, door):
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "testserver")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver",
                                 cookies={direct_login.TG_NONCE_COOKIE: NONCE}, headers={"accept": "text/html"}) as c:
        reply = await enter(c, door, signed(age=auth.WIDGET_AUTH_TTL_S + 60))
        assert reply.status_code == 403 and "подождите до 5 минут" in reply.text
        await closed_sessions.close_all()
        reply = await enter(c, door, signed(age=1))
        assert reply.status_code == 403 and "подождите до 5 минут" in reply.text


@pytest.mark.parametrize("path", [OUT[CONSOLE], OUT_ALL[CONSOLE]])
async def test_a_console_logout_is_known_to_the_previous_release(sqlite_db, path):
    cookie = console_token()
    await call(CONSOLE, cookie, path, "POST")
    async with sqlite_db() as s:
        assert await s.get(ConsoleRevokedSessionRow, session._claims(cookie)[0]) is not None


@both
async def test_one_check_serves_the_cache_time(monkeypatch, door):
    seen, cookie = count_queries(monkeypatch), token(door)
    for _ in range(3):
        assert await works(door, cookie)
    assert len(seen) == 1
    monkeypatch.setattr(closed_sessions, "CACHE_S", 0)
    await works(door, cookie)
    assert len(seen) == 2


async def test_a_login_closed_elsewhere_is_noticed_after_the_cache_time(monkeypatch):
    cookie = token(DASHBOARD)
    assert await works(DASHBOARD, cookie)
    await closed_sessions_repo.revoke(auth.session_claims(cookie)[0])
    monkeypatch.setattr(closed_sessions, "CACHE_S", 0)
    assert not await works(DASHBOARD, cookie)


async def test_requests_without_our_cookie_never_ask_the_database(monkeypatch):
    seen = count_queries(monkeypatch)
    for cookie in ("", "junk", auth.issue_session()[0] + "0"):
        await call(DASHBOARD, cookie, PAGE[DASHBOARD])
    await call(DASHBOARD, token(DASHBOARD), "/console/static/img/mark.svg")
    assert seen == []


async def test_a_check_started_before_the_logout_does_not_reopen_it(monkeypatch):
    cookie = token(DASHBOARD)
    key, login_at = auth.session_claims(cookie)

    async def slow(*_):
        await closed_sessions.close(key)
        return False, None
    monkeypatch.setattr(closed_sessions_repo, "find", slow)
    await closed_sessions.refresh(key, login_at)
    assert closed_sessions.is_closed(key, login_at) and not auth.is_owner_session(cookie)


@both
async def test_logout_everywhere_needs_the_owner_and_our_page(door):
    cookie = token(door)
    assert (await call(door, "", OUT_ALL[door], "POST")).status_code in (303, 401)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver",
                                 cookies={COOKIE[door]: cookie}) as c:
        assert (await c.post(OUT_ALL[door], headers={"origin": "https://other.example"})).status_code == 403
    assert await works(door, cookie)


async def test_the_dashboard_asks_before_closing_everything():
    cookie = token(DASHBOARD)
    page = await call(DASHBOARD, cookie, "/api/logout-all")
    assert page.status_code == 200 and "Выйти везде?" in page.text and await works(DASHBOARD, cookie)
    assert (await call(DASHBOARD, "", "/api/logout-all")).headers["location"] == "/login"


async def test_the_table_has_hashes_only_and_cleans_itself(sqlite_db):
    async with sqlite_db() as s:
        s.add(ClosedSessionRow(session_sha256="old", closed_at=utc_naive_now() - closed_sessions_repo.KEEP - timedelta(1)))
        s.add(ClosedSessionRow(session_sha256="kept", closed_at=utc_naive_now() - timedelta(days=30)))
    cookie = console_token()
    await session.revoke(cookie)
    async with sqlite_db() as s:
        rows = set((await s.scalars(select(ClosedSessionRow.session_sha256))).all())
    assert "kept" in rows and "old" not in rows and len(rows) == 2
    assert session._claims(cookie)[0] not in rows and all(len(r) == 64 for r in rows - {"kept"})
    assert closed_sessions_repo.KEEP.total_seconds() > max(auth.TTL, session.MAX_TTL_S)
