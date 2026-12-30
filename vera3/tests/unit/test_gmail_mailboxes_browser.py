"""Mailbox rows of the Gmail connector in the isolated console."""
from __future__ import annotations

import pytest
import test_console_browser as browser
from test_console_browser import open_connector, open_console, shot, view

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_access_and_reconnect_per_mailbox(served, chromium, sqlite_db, monkeypatch, width):
    from dashboard.console import connectors
    from dashboard.gmail_oauth_repo import save_gmail_refresh_token

    monkeypatch.setattr(connectors, "gmail_oauth_configured", lambda: True)
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dashboard.invalid")
    reader = await save_gmail_refresh_token("a.very.long.synthetic.name@example.test", "one", can_mark=False, generation=0)
    marker = await save_gmail_refresh_token("second@example.test", "two", can_mark=True, generation=0)
    work = await save_gmail_refresh_token("me@itstep.org", "three", can_mark=False, generation=0)
    page, errors = await open_console(chromium, served, width, "#connectors")
    page.set_default_timeout(10000)
    section = view(page, "connectors")
    panel = await open_connector(page, "gmail")
    for ident, text in ((reader, "Только чтение"), (marker, "Может помечать прочитанными"),
                        (work, "Рабочий, только чтение")):
        await panel.locator(f'[data-mailbox="{ident}"]').get_by_text(text, exact=True).wait_for()
    links = panel.get_by_role("link", name="Переподключить")
    assert await links.count() == 2  # none for the work mailbox
    assert (await links.first.get_attribute("href")).endswith(f"/sources/gmail/connect/{reader}")
    assert await panel.get_by_role("link", name="Добавить ящик").count() == 1
    assert "a.very.long.synthetic.name@example.test" in await panel.inner_text()
    await panel.scroll_into_view_if_needed()
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, f"{width}-gmail-mailboxes")
    assert not errors
    await page.context.close()
