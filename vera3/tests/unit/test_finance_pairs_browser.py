"""«Это одна покупка» в истории и в дне календаря. Имена и суммы выдуманы."""
from __future__ import annotations

from datetime import date

import pytest
import test_console_browser as browser
from dashboard.console.finance import fx_days, ledger, same_purchase
from dashboard.console.studio_team import state as st
from page_clock import on_day

real_chromium, served = browser.chromium, browser.served
pytestmark = pytest.mark.asyncio
TODAY = date(2026, 12, 18)


@pytest.fixture
def chromium(real_chromium):
    """Страница живёт в том же дне, что и записи теста."""
    return on_day(real_chromium, TODAY)


async def record(key: str, title: str, amount: str, currency: str, day: int, proof: str = "") -> None:
    body = ledger.Record(rev=0, kind="expense", title=title, amount=amount, currency=currency, day=date(2026, 12, day), account="Карта Бета")
    await st.edit(ledger.STORE, key, 0, {**body.clean(), "source": "Gmail" if key.startswith("evt-") else "Вручную", "proof": proof})


@pytest.mark.parametrize(("width", "height"), [(375, 812), (1280, 900)])
async def test_owner_answers_about_similar_rows(served, chromium, monkeypatch, width, height):
    monkeypatch.setitem(browser.WIDTHS, width, height)
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    for day in ("2026-12-03", "2026-12-09"):
        await st.put(fx_days.STORE, day, {"usd": {"VND": "25000"}})
    await record("evt-1-0", "Письмо о подписке", "10", "USD", 3)
    await record("charge", "Списание по карте", "251000", "VND", 4)
    await record("evt-2-0", "Письмо о рекламе", "4", "USD", 9)
    await record("one", "Списание первое", "100000", "VND", 10)
    await record("two", "Списание второе", "100000", "VND", 11)
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
        await history.get_by_text("Письмо о рекламе", exact=True).wait_for()
        await page.wait_for_load_state("networkidle")
        await history.get_by_role("button", name="Та же покупка? Вариантов: 2").click()
        twins = history.locator(".fin-twins")
        assert await twins.locator(".fin-twin").count() == 2
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert await twins.locator(".fin-label").evaluate_all("nodes => nodes.every(n => n.clientWidth >= 180)")
        await twins.scroll_into_view_if_needed()
        await browser.shot(page, f"finance-pairs-options-{width}")
        await twins.get_by_role("button", name="Это разные покупки: 100 000 VND, 10 декабря").click()
        await history.get_by_role("button", name="Та же покупка? Вариантов: 2").wait_for(state="detached")
        assert [d["same"] for d in await st.rows(same_purchase.STORE)] == [False]

        await view.get_by_role("button", name="Календарь", exact=True).click()
        await view.locator('[data-key="day:2026-12-03"]').click()
        panel = view.get_by_role("region", name="Выбранный день")
        await panel.get_by_role("button", name="Та же покупка?").click()
        await panel.get_by_role("button", name="Это одна покупка: 251 000 VND, 4 декабря").click()
        await panel.get_by_text("Переводы и справочные", exact=False).wait_for()
        assert "уже посчитана в другой строке" in await panel.inner_text()
        for summary in await panel.locator(".fin-more > summary").all():  # записанная связь лежит в подробностях строки
            await summary.click()
        await panel.get_by_role("button", name="Связанная строка").first.click()
        assert "Подтвердили вы" in await panel.inner_text()
        await panel.scroll_into_view_if_needed()
        await browser.shot(page, f"finance-pairs-linked-{width}")
        await panel.get_by_role("button", name="Снять связь: 251 000 VND, 4 декабря").click()
        await panel.get_by_role("button", name="Та же покупка?").wait_for()
        assert sorted(str(d["same"]) for d in await st.rows(same_purchase.STORE)) == ["False", "None"]
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize(("width", "height"), [(375, 812), (1280, 900)])
async def test_receipt_letter_and_charge_are_joined_one_by_one(served, chromium, monkeypatch, width, height):
    """Чек продавца, письмо и списание: после первой связи третья строка ещё предлагается, потом видны обе связи."""
    monkeypatch.setitem(browser.WIDTHS, width, height)
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    for day in ("2026-12-02", "2026-12-03"):
        await st.put(fx_days.STORE, day, {"usd": {"VND": "25000"}})
    await record("evt-1-0", "Письмо о подписке", "10", "USD", 3, proof="номер банка")
    await record("evt-2-0", "Чек за подписку", "10", "USD", 2)
    await record("charge", "Списание по карте", "251000", "VND", 4)
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
        charge = history.locator(".fin-explain", has=page.locator('[data-key="pair:charge"]'))
        await charge.get_by_role("button", name="Та же покупка? Вариантов: 2").click()
        await charge.get_by_role("button", name="Это одна покупка: 10 USD, 3 декабря").first.click()
        await charge.get_by_role("button", name="Связано · похожа ещё одна строка").click()
        assert await charge.locator(".fin-twin").count() == 2
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        await charge.scroll_into_view_if_needed()
        await browser.shot(page, f"finance-pairs-third-{width}")
        await charge.get_by_role("button", name="Это одна покупка: 10 USD, 2 декабря").click()
        await history.locator('[data-key="pair:charge"]', has_text="Связанные строки: 2").wait_for(state="attached")  # вопроса больше нет: связь ушла в подробности
        assert not errors
    finally:
        await page.context.close()
