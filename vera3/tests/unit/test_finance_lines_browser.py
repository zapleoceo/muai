"""Balance lines in Chromium: synthetic accounts, growth and drop, a gap and two currencies."""
from datetime import timedelta

import pytest
import test_console_browser as browser
from dashboard.console.finance import balances, ledger, mono_sync
from dashboard.console.studio_team import state as st

chromium = browser.chromium
served = browser.served
DAYS = 120


def curve(n: int, start: float, peak: float, end: float) -> float:
    half = DAYS // 2
    return start + (peak-start)*n/half if n <= half else peak + (end-peak)*(n-half)/(DAYS-1-half)


async def seed() -> None:
    first = ledger.today() - timedelta(days=DAYS-1)
    usd, vnd = [], []
    for n in range(DAYS):
        day = (first + timedelta(days=n)).isoformat()
        usd.append({"day": day, "account": "Карта A", "balance": f"{curve(n, 1000, 2600, 1300):.2f}"})
        usd.append({"day": day, "account": "Сбережения", "balance": f"{3000 + n*12:.2f}"})
        if n == 40:
            usd.append({"day": day, "account": "Кредитка", "balance": None})
        elif not 40 < n < 62:
            usd.append({"day": day, "account": "Кредитка", "balance": f"{-200 - n*4:.2f}"})
        vnd.append({"day": day, "account": "BIDV", "balance": f"{curve(n, 20e6, 34e6, 26e6):.0f}"})
        vnd.append({"day": day, "account": "Наличные", "balance": f"{3e6 - n*9000:.0f}"})
    usd.append({"day": ledger.today().isoformat(), "account": "Счёт мамы", "balance": "99999", "mono": "mock-m"})
    await st.put(mono_sync.STORE, "mother", {"accounts": {"mock-m": {"account": "Счёт мамы", "currency": "USD"}}})
    await st.put(balances.STORE, "USD", {"snapshots": usd})
    await st.put(balances.STORE, "VND", {"snapshots": vnd})


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_balance_lines_per_account(served, chromium, width):
    await seed()
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        charts = view.locator(".fin-lines-chart")
        await charts.first.wait_for()
        assert await charts.count() == 1
        codes = view.get_by_role("group", name="Валюта графика")
        await codes.get_by_role("button", name="VND").click()
        vnd = view.get_by_role("figure", name="Остатки счетов в VND")
        assert [await k.inner_text() for k in await vnd.locator(".fin-lines-key span").all()] == \
            ["BIDV", "Наличные", "Итог"]
        assert await vnd.locator('.fin-lines-path[data-slot="total"]').count() == 1
        await vnd.locator(".fin-lines-plot").press("End")
        await browser.shot(page, f"fin-lines-vnd-{width}")
        await codes.get_by_role("button", name="USD").click()
        usd = view.get_by_role("figure", name="Остатки счетов в USD")
        assert [await k.inner_text() for k in await usd.locator(".fin-lines-key span").all()] == \
            ["Карта A", "Кредитка", "Сбережения", "Итог"]
        assert "мамы" not in await view.inner_text()
        assert await usd.locator('.fin-lines-path[data-slot="1"]').count() == 2
        assert await usd.locator('.fin-lines-path[data-slot="total"]').count() == 2
        first = await view.locator(".fin-lines").bounding_box()
        tabs = await view.locator(".fin-tabs").bounding_box()
        assert first and tabs and first["y"] < tabs["y"] + 200
        plot = usd.locator(".fin-lines-plot")
        await plot.press("End")
        tip = usd.locator(".fin-lines-tip")
        assert "Сбережения" in await tip.inner_text()
        assert (await usd.locator(".fin-lines-total").inner_text()).replace("\xa0", " ") == "5 052"
        await plot.press("Home")
        for _ in range(50):
            await plot.press("ArrowRight")
        assert await tip.locator(".fin-lines-row", has_text="Кредитка").locator("strong").inner_text() == "—"
        assert await usd.locator(".fin-lines-total").inner_text() == "—"
        await usd.get_by_role("button", name="Сбережения").click()
        assert await usd.get_by_role("button", name="Сбережения").get_attribute("aria-pressed") == "false"
        assert await usd.locator('.fin-lines-path[data-slot="2"]').count() == 0
        await usd.get_by_role("button", name="Сбережения").click()
        assert await browser.no_sideways_scroll(page)
        box = await plot.bounding_box()
        assert box
        await page.mouse.click(box["x"] + box["width"]*.62, box["y"] + box["height"]/2)
        await tip.wait_for()
        await browser.shot(page, f"fin-lines-{width}")
        assert not errors
    finally:
        await page.context.close()


async def redrawn(view, act) -> None:
    """Runs act and waits until the chart element has been rebuilt."""
    await view.locator(".fin-lines-chart").first.evaluate("el => el.dataset.probe = '1'")
    await act()
    await view.locator(".fin-lines-chart:not([data-probe])").first.wait_for()


@pytest.mark.asyncio
async def test_balance_lines_keep_picked_day(served, chromium):
    await seed()
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        usd = view.get_by_role("figure", name="Остатки счетов в USD")
        plot = usd.locator(".fin-lines-plot")
        await plot.wait_for()
        box = await plot.bounding_box()
        assert box
        await page.mouse.click(box["x"] + box["width"]*.3, box["y"] + box["height"]/2)
        await usd.get_by_role("button", name="Карта A").click()
        head = usd.locator(".fin-lines-head")
        picked = await head.inner_text()
        await plot.press("End")
        latest = await head.inner_text()
        await page.mouse.click(box["x"] + box["width"]*.3, box["y"] + box["height"]/2)
        assert await head.inner_text() == picked != latest

        async def same() -> None:
            assert await head.inner_text() == picked
            assert await usd.get_by_role("button", name="Карта A").get_attribute("aria-pressed") == "false"
            assert await usd.locator('.fin-lines-path[data-slot="0"]').count() == 0

        await redrawn(view, lambda: view.get_by_label("Направление", exact=True).select_option("expense"))
        await same()
        await redrawn(view, lambda: view.get_by_role("button", name="Обновить финансы").click())
        await same()
        assert not errors
    finally:
        await page.context.close()
