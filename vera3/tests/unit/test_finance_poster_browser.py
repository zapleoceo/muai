"""Депозит Poster на экране «Финансы»: ответ на вопрос и нулевой остаток. Данные вымышленные, без сети."""
from __future__ import annotations

import pytest
import test_console_browser as browser
import test_finance_poster as kit
from dashboard.console.finance import poster, poster_names, poster_sync

chromium = browser.chromium
served = browser.served
server = kit.server
cafe = kit.cafe
DIVIDEND = kit.DIVIDEND
rows_of = kit.rows_of
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [320, 1280])
async def test_owner_confirms_a_candidate_in_the_console(served, chromium, cafe, width):
    await poster_sync.tick()
    page, errors = await browser.open_console(chromium, served, max(width, 375), "#finance")
    try:
        await page.set_viewport_size({"width": width, "height": 740})
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True})  # палец: цель 44 px
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="На разбор", exact=True).click()
        row = view.locator(f'.fin-entry[data-key="deposit:{DIVIDEND}-6"]')
        await row.get_by_text("Нужно подтвердить", exact=False).wait_for()
        for dark in (False, True):
            await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
            yes, no = await row.locator("button").evaluate_all("""buttons => buttons.map(b => {
                const r = b.getBoundingClientRect(), s = getComputedStyle(b);
                return {left: r.left, right: r.right, top: r.top, height: r.height,
                        border: parseFloat(s.borderTopWidth), color: s.borderTopColor};})""")
            assert yes["top"] == no["top"] and 0 < no["left"] - yes["right"] <= 12 and no["right"] <= width
            for button in (yes, no):
                assert button["height"] >= 44 and button["border"] >= 1 and button["color"] != "rgba(0, 0, 0, 0)"
            assert await browser.no_sideways_scroll(page)
        await row.get_by_role("button", name="Моя операция", exact=True).click()
        await row.wait_for(state="detached")
        await view.get_by_role("button", name="Баланс", exact=True).click()
        await row.locator("summary").first.click()  # решённое вопросом не висит: кнопка в подробностях
        await row.get_by_role("button", name="Вернуть на проверку", exact=True).wait_for()
        assert await row.get_attribute("data-direction") == "unknown"
        assert "дивиденд" not in (await row.inner_text()).lower()
        assert (await rows_of(DIVIDEND))["6"]["account_owner"] == "self"
        assert not (await rows_of(DIVIDEND))["6"]["dividend_forecast_confirmed"]
        # Ownership alone stays unknown. Purpose is a separate explicit choice.
        await row.get_by_text("Уточнить назначение выплаты", exact=True).click()
        confirm = row.get_by_role("button", name="Подтвердить: дивиденды для прогноза", exact=True)
        await confirm.wait_for()
        assert await row.get_attribute("data-direction") == "unknown"
        await confirm.click()
        await row.get_by_text("Назначение подтверждено для прогноза", exact=False).wait_for()
        proved = (await rows_of(DIVIDEND))["6"]
        assert proved["dividend_forecast_confirmed"]
        assert (proved["poster_direction"], proved["status"]) == ("unknown", "reference")
        # Своя по правилу: вопроса нет, но ошибку можно поправить и вернуть.
        auto = view.locator(f'.fin-entry[data-key="deposit:{DIVIDEND}-4"]')
        assert await auto.get_by_text("Нужно подтвердить", exact=False).count() == 0
        await auto.locator("summary").first.click()
        await auto.get_by_role("button", name="Не моя", exact=True).click()
        await auto.get_by_role("button", name="Всё-таки моя", exact=True).click()
        await auto.get_by_role("button", name="Не моя", exact=True).wait_for()
        await view.get_by_role("button", name="Источники", exact=True).click()
        sources = view.get_by_role("region", name="Счета", exact=True)
        deposit = sources.locator(".fin-source-row").filter(has_text=poster_names.ACCOUNT)
        await deposit.wait_for()
        assert await deposit.get_by_text("Прямое подключение · Poster", exact=True).is_visible()
        assert "1 234 000 VND" in " ".join((await deposit.inner_text()).split())
        assert not errors
    finally:
        await page.context.close()


async def test_zero_deposit_is_folded(served, chromium, server):
    server.answers[poster.CLIENT]["response"][0]["ewallet"] = "0"
    await poster_sync.tick()
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_text("в расходы не входит", exact=False).first.wait_for()
        paid = view.locator('.fin-entry[data-direction="expense"][data-tone="expense"]').filter(has_text="чек № 11")
        assert await paid.count() == 1  # оплата с депозита — расход, красная
        assert await view.locator('.fin-entry[data-direction="expense"]').get_by_text("Заказ оплачен: картой", exact=False).count() == 1
        await view.get_by_role("button", name="Источники", exact=True).click()
        sources = view.get_by_role("region", name="Счета", exact=True)
        folded = sources.locator("details")
        await folded.locator("summary").wait_for()
        deposit = folded.locator(".fin-source-row").filter(has_text=poster_names.ACCOUNT)
        assert await deposit.count() == 1
        assert not await folded.evaluate("node => node.open")
        assert await deposit.is_hidden()
        await folded.locator("summary").click()
        await deposit.get_by_text(poster_names.ACCOUNT, exact=True).wait_for()
        assert await deposit.get_by_text("0 VND", exact=True).is_visible()
        assert not errors
    finally:
        await page.context.close()
