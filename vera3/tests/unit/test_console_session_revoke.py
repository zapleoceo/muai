"""Серверный отзыв входа пульта: sid в куке, таблица отзывов, поток закрывается после выхода."""
from __future__ import annotations

import asyncio
import time
from contextlib import aclosing

import pytest
from console_kit import client, console_app, console_token
from dashboard import closed_sessions, closed_sessions_repo
from dashboard.auth import OWNER_ID, read_signed, sign
from dashboard.console import live, session
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ClosedSessionRow

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
API = "/console/api/overview"


def signed_in(cookie: str):
    c = client(console_app(), signed_in=False)
    c.cookies.set(session.CONSOLE_COOKIE, cookie)
    return c


def sid_of(cookie: str) -> str | None:
    return session._claims(cookie)[0]


async def logout(cookie: str) -> None:
    async with signed_in(cookie) as c:
        assert (await c.post("/console/logout")).status_code == 200


async def test_two_logins_in_the_same_second_are_revoked_independently():
    login_at = int(time.time())
    first, second = console_token(login_at), console_token(login_at)
    assert sid_of(first) != sid_of(second)
    await logout(first)
    async with signed_in(first) as c:
        assert (await c.get(API)).status_code == 401
    async with signed_in(second) as c:
        assert (await c.get(API)).status_code == 200


async def test_a_copy_of_the_old_cookie_is_refused_everywhere_after_logout():
    cookie = console_token()
    await logout(cookie)
    async with signed_in(cookie) as c:
        assert (await c.get(API)).status_code == 401
        assert (await c.get("/console/api/stream")).status_code == 401
        page = await c.get("/console/")
    # отозванный вход видит страницу входа, а не оболочку, которая уйдёт в 401 и зациклится
    assert "Войти через Telegram" in page.text


async def test_revocation_survives_a_new_process():
    cookie = console_token()
    await logout(cookie)
    closed_sessions.forget()
    async with signed_in(cookie) as c:
        assert (await c.get(API)).status_code == 401


async def test_a_legacy_cookie_without_sid_is_no_longer_accepted():
    now = int(time.time())
    legacy = sign(f"console:{OWNER_ID}:{now}:{now}")
    assert session.session_times(legacy) is None
    async with signed_in(legacy) as c:
        assert (await c.get(API)).status_code == 401
        assert "Войти через Telegram" in (await c.get("/console/")).text


async def test_rotation_keeps_the_sid():
    issued = int(time.time()) - session.ROTATE_AFTER_S - 5
    old = sign(f"console:{OWNER_ID}:{'a' * 32}:{issued}:{issued}")
    async with signed_in(old) as c:
        response = await c.get(API)
    fresh = response.cookies.get(session.CONSOLE_COOKIE)
    assert response.status_code == 200 and sid_of(fresh) == "a" * 32
    assert read_signed(fresh) != read_signed(old)


async def test_an_open_stream_closes_after_logout_from_another_tab():
    cookie = console_token()

    async def allowed() -> bool:
        return await session.active_session(cookie) is not None

    out: list[str] = []
    async with aclosing(live.change_stream(None, live_never, allowed, poll_s=0)) as stream:
        async for frame in stream:
            out.append(frame)
            await logout(cookie)
    assert len(out) == 1 and out[0].startswith(f"retry: {live.RETRY_MS}")


async def live_never() -> bool:
    return False


def broken(monkeypatch) -> None:
    async def fail(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("db down"))

    monkeypatch.setattr(closed_sessions_repo, "find", fail)
    monkeypatch.setattr(closed_sessions_repo, "revoke", fail)


async def test_without_the_revocation_check_no_data_is_served(monkeypatch):
    cookie = console_token()
    broken(monkeypatch)
    async with signed_in(cookie) as c:
        api = await c.get(API)
        stream = await c.get("/console/api/stream")
        page = await c.get("/console/")
    assert (api.status_code, stream.status_code, page.status_code) == (503, 503, 503)
    assert "Сводка" not in page.text and "недоступна" in page.text


async def test_logout_without_the_db_is_an_honest_503_and_drops_the_cookie(monkeypatch):
    cookie = console_token()
    broken(monkeypatch)
    async with signed_in(cookie) as c:
        response = await c.post("/console/logout")
    assert response.status_code == 503 and "не записан" in response.json()["detail"]
    assert f"{session.CONSOLE_COOKIE}=" in response.headers["set-cookie"]
    assert "Max-Age=0" in response.headers["set-cookie"] or "expires=" in response.headers["set-cookie"].lower()


async def test_an_open_stream_closes_when_the_check_becomes_unavailable(monkeypatch):
    real = session.active_session
    calls = {"n": 0}

    async def flaky(token):
        calls["n"] += 1
        if calls["n"] > 2:
            raise session.SessionCheckUnavailable("down")
        return await real(token)

    monkeypatch.setattr(live, "POLL_S", 0)
    monkeypatch.setattr(session, "active_session", flaky)
    async with signed_in(console_token()) as c:
        response = await c.get("/console/api/stream")
    assert response.status_code == 200 and calls["n"] >= 3
    assert "event: change" not in response.text


async def test_repeated_and_parallel_logout_of_one_sid_is_idempotent():
    cookie = console_token()
    await asyncio.gather(logout(cookie), logout(cookie), logout(cookie))
    await logout(cookie)
    async with get_session() as s:
        rows = (await s.execute(select(func.count()).select_from(ClosedSessionRow))).scalar()
    assert rows == 1



async def test_denial_reason_distinguishes_signed_expiry_from_revocation_and_unknown():
    now = int(time.time())
    expired = sign(f"console:{OWNER_ID}:{'b' * 32}:{now - session.IDLE_TTL_S - 1}:{now - session.IDLE_TTL_S - 1}")
    async with signed_in(expired) as c:
        response = await c.get(API)
        assert response.status_code == 401
        assert response.headers["X-Vera-Session-Reason"] == "expired"
    await closed_sessions.close(session.login_key("b" * 32), "b" * 32)
    async with signed_in(expired) as c:
        response = await c.get(API)
        assert response.status_code == 401
        assert response.headers["X-Vera-Session-Reason"] == "revoked"
    for cookie in ("invalid", ""):
        async with signed_in(cookie) as c:
            response = await c.get(API)
            assert response.status_code == 401
            assert response.headers["X-Vera-Session-Reason"] == "unknown"


async def test_denial_reason_sees_a_revocation_written_by_another_process():
    """Память о входе ещё свежая, а отозвал его кто-то мимо неё: причина отказа берётся из базы, не из памяти."""
    old = int(time.time()) - session.IDLE_TTL_S - 1
    async with signed_in(sign(f"console:{OWNER_ID}:{'c' * 32}:{old}:{old}")) as c:
        assert (await c.get(API)).headers["X-Vera-Session-Reason"] == "expired"
        await closed_sessions_repo.revoke(session.login_key("c" * 32))
        await closed_sessions.refresh(session.login_key("c" * 32), old)
        assert not closed_sessions.is_closed(session.login_key("c" * 32), old)  # память ещё действует
        assert (await c.get(API)).headers["X-Vera-Session-Reason"] == "revoked"
