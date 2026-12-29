"""OpenCode Go in the subscriptions window: sign-in by a code, cancel and sign-out, down to 320 px."""
from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio

LINK = "https://opencode.ai/console/device?user_code=WXYZ-1234"
WAITING = {"id": 5, "state": "awaiting_user", "active": True, "polling": True, "wants_code": False,
           "auth_url": LINK, "user_code": "WXYZ-1234", "expires_at": "2026-12-26T10:10:00Z",
           "updated_at": "2026-12-26T10:00:00Z"}


@pytest.mark.parametrize("width", [320, 1280])
async def test_opencode_sign_in_cancel_and_sign_out(served, chromium, sqlite_db, width, monkeypatch):
    monkeypatch.setitem(shared.WIDTHS, 320, 700)
    page, errors = await shared.open_console(chromium, served, width, "#broker-subscriptions")
    account = {"provider": "opencode-sub", "account_id": "owner", "name": "OCG_owner", "app": "OpenCode Go",
               "state": "logged_out", "can_sign_out": False, "checked_at": "2026-12-26T09:00:00Z",
               "notice": "Turn off Use balance", "notice_url": "https://opencode.ai/console", "login": None}
    claude = {"provider": "claude-sub", "account_id": "owner", "name": "Fixture Claude", "state": "ok"}
    panel, writes = {}, []

    async def data(route):
        path = urlsplit(route.request.url).path.removeprefix("/console/api/studio/broker/")
        if route.request.method == "POST":
            writes.append(path)
            if path.endswith("/login"):
                panel.clear()
                panel.update(WAITING)
            elif path.endswith("/cancel"):
                panel.update(state="cancelled", active=False, polling=False, auth_url=None, user_code=None)
            elif path.endswith("/logout"):
                account.update(state="logged_out", can_sign_out=False, checked_at="2026-12-26T10:06:00Z")
        if path == "subscriptions":
            await route.fulfill(json={"accounts": [claude, {**account, "login": panel or None}]})
        else:
            await route.fulfill(json={"ok": True} if path.endswith("/logout") else panel)

    async def fits():
        assert await page.evaluate("""() => [document.documentElement,
            ...document.querySelectorAll('.bs-settings, .bs-settings *, .bs-layout')]
            .every(e => e.scrollWidth <= e.clientWidth + 1 || !e.clientWidth)""")

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    page.set_default_timeout(8000)
    await page.get_by_role("button", name="Fixture Claude", exact=False).wait_for()
    card = page.get_by_role("button", name="OCG_owner", exact=False)
    await card.get_by_text("Требуется вход").wait_for()
    await card.click()
    settings = page.get_by_role("complementary", name="Настройки подписки")
    await settings.get_by_text("выключите Use balance", exact=False).wait_for()
    assert "$0" in await settings.inner_text()
    console = settings.get_by_role("link", name="Открыть консоль OpenCode")
    assert await console.get_attribute("href") == "https://opencode.ai/console"
    assert await settings.get_by_role("button", name="Выйти").count() == 0
    await fits()
    await shared.shot(page, f"opencode-start-{width}")

    await settings.get_by_role("button", name="Войти", exact=True).click()
    await settings.get_by_text("WXYZ-1234").wait_for()
    link = settings.get_by_role("link", name="Открыть страницу входа")
    assert await link.get_attribute("href") == LINK
    await settings.get_by_text("Действует до", exact=False).wait_for()
    assert await settings.locator("input").count() == 0
    await fits()
    await shared.shot(page, f"opencode-code-{width}")
    await settings.get_by_role("button", name="Отменить вход").click()
    await settings.get_by_text("Вход отменён").wait_for()

    await settings.get_by_role("button", name="Войти", exact=True).click()
    await settings.get_by_text("WXYZ-1234").wait_for()
    account.update(state="ok", can_sign_out=True, checked_at="2026-12-26T10:04:59Z", plan="Home")
    panel.update(state="done", active=False, polling=False, auth_url=None, user_code=None,
                 updated_at="2026-12-26T10:05:00Z")
    await settings.get_by_role("button", name="Выйти", exact=True).wait_for()
    await settings.get_by_text("Вход выполнен").wait_for()
    await fits()
    await shared.shot(page, f"opencode-ok-{width}")

    await settings.get_by_role("button", name="Выйти", exact=True).click()
    await settings.get_by_role("status").get_by_text("Требуется вход").wait_for()
    assert await settings.get_by_role("button", name="Выйти").count() == 0
    text = await settings.inner_text()
    assert "Вход выполнен" not in text and "undefined" not in text and "null" not in text
    assert writes == ["subscriptions/opencode-sub/owner/login", "subscription-logins/5/cancel",
                      "subscriptions/opencode-sub/owner/login", "subscriptions/opencode-sub/owner/logout"]
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [320, 1280])
async def test_waiting_for_the_code_keeps_focus_selection_and_the_link(served, chromium, sqlite_db, width, monkeypatch):
    monkeypatch.setitem(shared.WIDTHS, 320, 700)
    page, errors = await shared.open_console(chromium, served, width, "#broker-subscriptions")
    account = {"provider": "opencode-sub", "account_id": "owner", "name": "OCG_owner", "state": "logged_out"}
    polls, broken = [], []

    async def data(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/subscriptions"):
            await route.fulfill(json={"accounts": [account]})
            return
        if path.endswith("/providers"):
            await route.fulfill(json={})
            return
        polls.append(1)
        await (route.fulfill(status=503, json={"detail": "x"}) if broken else route.fulfill(json=WAITING))

    async def polled(times):
        seen = len(polls)
        async with asyncio.timeout(20):
            while len(polls) < seen + times:
                await asyncio.sleep(0.1)

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    page.set_default_timeout(8000)
    await page.get_by_role("button", name="OCG_owner", exact=False).click()
    settings = page.get_by_role("complementary", name="Настройки подписки")
    code = settings.get_by_text("WXYZ-1234")
    await code.evaluate("e => getSelection().selectAllChildren(e)")
    cancel = settings.get_by_role("button", name="Отменить вход")
    await cancel.focus()

    async def untouched():
        assert await cancel.evaluate("e => e === document.activeElement")
        assert await page.evaluate("String(getSelection())") == "WXYZ-1234"
        assert await settings.get_by_role("link", name="Открыть страницу входа").is_visible()

    await polled(3)
    await untouched()
    broken.append(1)
    await settings.get_by_text("Нет связи. Проверяем дальше.").wait_for()
    await polled(2)
    await untouched()
    broken.clear()
    await settings.get_by_text("Нет связи").wait_for(state="hidden")
    await untouched()
    await page.context.close()
    assert all("503" in str(e) for e in errors)


async def test_sign_out_waits_as_long_as_the_server(served, chromium, sqlite_db):
    page, errors = await shared.open_console(chromium, served, 1280, "#broker-subscriptions")
    account = {"provider": "opencode-sub", "account_id": "owner", "name": "OCG_owner", "state": "ok",
               "can_sign_out": True, "checked_at": "2026-12-26T10:00:00Z"}
    asked, answer = asyncio.Event(), asyncio.Event()

    async def data(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/logout"):
            asked.set()
            await answer.wait()
            account.update(state="logged_out", can_sign_out=False)
        await route.fulfill(json={"accounts": [account]} if path.endswith("/subscriptions") else {})

    await page.route("**/console/api/studio/broker/**", data)
    await page.clock.install()
    await page.reload()
    page.set_default_timeout(8000)
    await page.get_by_role("button", name="OCG_owner", exact=False).click()
    settings = page.get_by_role("complementary", name="Настройки подписки")
    await settings.get_by_role("button", name="Выйти", exact=True).click()
    await asyncio.wait_for(asked.wait(), 8)
    await page.clock.run_for(61000)
    await settings.get_by_text("Выходим…").wait_for()
    answer.set()
    await settings.get_by_role("status").get_by_text("Требуется вход").wait_for()
    assert not errors
    # no answer at all: the button does not wait for ever, and the card says that the result is unknown
    account.update(state="ok", can_sign_out=True)
    asked.clear()
    answer.clear()
    await page.locator("button.tool[title=Обновить]").click()
    await settings.get_by_role("button", name="Выйти", exact=True).click()
    await asyncio.wait_for(asked.wait(), 8)
    await page.clock.run_for(76000)
    await settings.get_by_text("Ответа нет. Выход мог выполниться, обновите статус.").wait_for()
    answer.set()
    await page.context.close()
