"""Two synthetic Telegram sessions in the isolated console."""
from __future__ import annotations

import pytest
import test_console_browser as browser
from test_console_browser import open_connector, open_console, shot, view

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_multiple_telegram_accounts(served, chromium, sqlite_db, monkeypatch, width):
    from test_inbox_dispatch import add, event
    from vera_shared import telegram_accounts as accounts
    from vera_shared.crypto import encrypt
    from vera_shared.db.models_sources import TelegramSessionRow

    monkeypatch.setenv("TELEGRAM_PHONE", "+10000000001")
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "mock")
    await add(sqlite_db, TelegramSessionRow(phone="+10000000001", session_string_enc=encrypt("one")))
    await accounts.save_telegram_slot("+10000000002", "new", "Запасной", "", 22, "two")
    first, second = await accounts.telegram_slots()
    for slot in (first, second):
        await accounts.telegram_pulse(slot, True)
    await add(sqlite_db, event(101, account="userbot"), event(102, account="tg:" + second.id,
              meta={"telegram_label": second.name, "telegram_slot": second.id}))
    page, errors = await open_console(chromium, served, width, "#connectors")
    page.set_default_timeout(10000)
    section = view(page, "connectors")
    panel = await open_connector(page, "telegram")
    link = panel.get_by_role("link", name="Добавить ещё Telegram")
    assert (await link.get_attribute("href")).endswith("/sources/telegram/connect/new")
    assert await link.get_attribute("target") == "_blank"
    assert "+100000000" not in await panel.inner_text()
    row = panel.locator("details", has_text=second.name)
    await row.locator("summary").click()
    await row.get_by_role("button", name="Отключить", exact=True).click()
    await row.get_by_role("button", name="Отмена").click()
    assert await accounts.telegram_active(second)
    await row.get_by_role("button", name="Отключить", exact=True).click()
    confirm = row.get_by_role("button", name="Подтвердить отключение")
    await confirm.scroll_into_view_if_needed()
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, f"{width}-telegram-revoke")
    await confirm.click()
    await row.get_by_text("Отключён", exact=True).wait_for()
    assert await accounts.telegram_active(first) and not await accounts.telegram_active(second)
    await page.goto(f"{served}/console/#inbox")
    inbox = view(page, "inbox")
    await inbox.get_by_role("button", name="Лента", exact=True).click()
    await inbox.get_by_role("button", name="Фильтры", exact=True).click()
    source = inbox.get_by_label("Источник входящих", exact=True)
    await source.select_option("telegram")
    chooser = inbox.get_by_label("Аккаунт Telegram", exact=True)
    await inbox.get_by_text("Telegram · Основной", exact=True).wait_for()
    await chooser.select_option(label=second.name)
    await inbox.get_by_text("Telegram · Основной", exact=True).wait_for(state="detached")
    await inbox.get_by_text("Telegram · Запасной", exact=True).wait_for()
    assert await chooser.input_value() == second.id
    assert await inbox.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await inbox.locator(".inbox-view-options").evaluate("""el => [...el.querySelectorAll("select")]
        .filter(node => !node.hidden).every(node => node.clientWidth > 50 && node.offsetHeight < 70)""")
    assert await inbox.locator(".inbox-search").evaluate("""el => [...el.querySelectorAll("button")]
        .filter(node => !node.hidden).every(node => node.clientWidth >= 36 && node.offsetHeight < 70)""")
    await shot(page, f"{width}-telegram-filter")
    await chooser.select_option(value="primary")
    await inbox.get_by_text("Telegram · Основной", exact=True).wait_for()
    await inbox.get_by_text("Telegram · Запасной", exact=True).wait_for(state="detached")
    await source.select_option("whatsapp")
    await chooser.wait_for(state="hidden")
    assert not errors
    await page.context.close()
