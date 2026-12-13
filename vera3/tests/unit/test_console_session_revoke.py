"""Серверный отзыв входа пульта: sid в куке, таблица отзывов, поток закрывается после выхода."""
from __future__ import annotations

import time
from contextlib import aclosing

import pytest
from console_kit import client, console_app, console_token
from dashboard.auth import OWNER_ID, read_signed, sign
from dashboard.console import live, session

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
    async with signed_in(cookie) as c:
        assert (await c.get(API)).status_code == 401


async def test_a_legacy_cookie_without_sid_still_works_and_is_reissued_with_one():
    now = int(time.time())
    legacy = sign(f"console:{OWNER_ID}:{now}:{now}")
    assert sid_of(legacy) is None and session.session_times(legacy) is not None
    async with signed_in(legacy) as c:
        response = await c.get(API)
    fresh = response.cookies.get(session.CONSOLE_COOKIE)
    assert response.status_code == 200 and fresh and sid_of(fresh) is not None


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
