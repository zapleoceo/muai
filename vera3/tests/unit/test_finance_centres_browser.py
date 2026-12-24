"""End-to-end balance filters and public key wizard, without a linked exchange."""
import os
from datetime import timedelta
from pathlib import Path

import pytest
import test_console_browser as browser
from dashboard.console.finance import balances, ledger

chromium = browser.chromium
served = browser.served


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_daily_chart_and_bybit_wizard(served, chromium, monkeypatch, width):
    for name in ("API_KEY", "API_SECRET", "PRIVATE_KEY_B64", "PRIVATE_KEY_FILE"):
        monkeypatch.delenv("VERA_BYBIT_" + name, raising=False)
    monkeypatch.setenv("TOKEN_SECRET", "local-only-" * 4)
    start = ledger.today().replace(day=1)
    month = start.isoformat()[:7]
    rev = 0
    for offset in range(0, ledger.today().day, 4):
        for account, value in (("Карта", 200+offset*4), ("Сбережения", 500-offset*2), ("Кредит", -150)):
            await balances.save(balances.Snapshot(month=month, currency="USD", rev=rev, account=account,
                                                  day=start+timedelta(days=offset), balance=value))
            rev += 1
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    page.set_default_timeout(9000)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        plot = view.locator(".fin-centres-plot")
        await plot.press("Home")
        total = view.locator(".fin-centres-total")
        assert await total.text_content() == "550 USD"
        await view.get_by_label("Включить Кредит").uncheck()
        await total.get_by_text("700 USD", exact=True).wait_for()
        assert await view.evaluate("v=>v.scrollWidth<=v.clientWidth+1")
        if os.getenv("LOCAL_CHART_PREVIEW"):
            await view.locator(".fin-centres").screenshot(path=Path(os.environ["LOCAL_CHART_PREVIEW"])/f"plot-{width}.png")
        await page.reload()
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        await plot.wait_for()
        assert not await view.get_by_label("Включить Кредит").is_checked()
        # Подключение счетов живёт у счетов на «Обзоре», а не в отдельной вкладке «Источники».
        await view.get_by_role("button", name="Баланс и история", exact=True).click()
        await view.get_by_text("Подключить счёт или изменить настройку", exact=True).click()
        await view.locator(".fin-mono > summary").click()
        await view.get_by_text("Мама · mono", exact=True).click()
        assert await view.get_by_label("Личный токен mono · Мама").is_visible()
        assert await view.evaluate("v=>v.scrollWidth<=v.clientWidth+1")
        await view.locator(".fin-mono > summary").click()
        await view.locator(".fin-bybit summary").click()
        await view.get_by_text("Получить открытый ключ", exact=True).click()
        pem = await view.get_by_label("Открытый RSA-ключ Веры").input_value()
        assert pem.startswith("-----BEGIN PUBLIC KEY-----")
        assert "PRIVATE KEY" not in await view.inner_text()
        assert not errors
    finally:
        await page.context.close()
