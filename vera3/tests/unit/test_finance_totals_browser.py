"""Combined balance chart in Chromium: one percent scale, period choice, zero and negative balances. Synthetic data."""
from datetime import timedelta

import pytest
import test_console_browser as browser
from dashboard.console.finance import balances, fx_repo, ledger
from dashboard.console.studio_team import state as st

chromium = browser.chromium
served = browser.served
NOTHING = "Без подтверждённого остатка: GBP"


def ago(n: int) -> str:
    return (ledger.today() - timedelta(days=n)).isoformat()


async def put(currency: str, account: str, points: list[tuple[int, str]], **extra) -> None:
    await st.put(balances.STORE, currency, {"rev": 1, "snapshots": [
        {"day": ago(n), "account": account, "balance": value, **extra} for n, value in points]})


async def seed() -> None:
    """Девять дней истории: USD растёт, UAH — долг, EUR сначала ноль, VND два дня, GBP только оценка."""
    await put("USD", "Карта A", [(n, str(1000 + (8-n)*25)) for n in range(8, -1, -1)])
    await put("UAH", "Чёрная", [(n, str(-1000 + (8-n)*50)) for n in range(8, -1, -1)])
    await put("EUR", "Конверт", [(n, "0" if n > 2 else "200" if n else "100") for n in range(8, -1, -1)])
    await put("VND", "Наличные", [(1, "20000000"), (0, "25000000")])
    await put("GBP", "Старый", [(300, "50")], estimated=True)


async def opened(chromium, served, width=1280):
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    await page.wait_for_load_state("networkidle")
    view = browser.window(page, "finance").locator(".fin-page")
    await view.locator(".fin-history-detail > summary").click()
    await view.get_by_role("button", name="Изменение валют, %").click()
    accounts = view.get_by_role("button", name="По счетам")
    if await accounts.get_attribute("aria-expanded") == "true":
        await accounts.click()
    figure = view.get_by_role("figure", name="Общий баланс по валютам")
    await figure.wait_for()
    return page, errors, view, figure


async def key(figure, code: str) -> str:
    return (await figure.locator(f'.fin-totals-key[data-key="{code}"]').inner_text()).replace("\xa0", " ")


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_all_currencies_open_on_one_honest_scale(served, chromium, width):
    await seed()
    page, errors, view, figure = await opened(chromium, served, width)
    try:
        assert await view.get_by_role("group", name="Валюта счетов").count() == 0
        codes = [await k.get_attribute("data-key") for k in await figure.locator(".fin-totals-key").all()]
        assert codes == ["VND", "USD", "UAH", "EUR"]
        assert "+25 % с" in await key(figure, "VND")
        assert "+20 %" in await key(figure, "USD")
        debt = await key(figure, "UAH")
        assert "+40 %" in debt  # долг уменьшился: линия вверх
        euro = await key(figure, "EUR")
        assert "-50 % с" in euro and "до этого 0" in euro
        assert NOTHING in await figure.inner_text()
        # Суммы стоят один раз, в «Текущем балансе»: под графиком только изменение.
        shown = (await figure.inner_text()).replace("\xa0", " ")
        assert "25 000 000" not in shown and "1 200" not in shown and "USD всего" not in shown
        now = (await view.get_by_role("region", name="Текущий баланс").inner_text()).replace("\xa0", " ")
        assert "25 000 000" in now and "1 200" in now
        assert await figure.locator('.fin-lines-path[data-slot="4"]').count() == 0
        assert await figure.locator(".fin-lines-path").count() == 4
        # Ось начинается с первого дня, где остаток известен, и об этом сказано.
        assert await figure.locator(".fin-lines-plot").get_attribute("aria-valuemax") == "9"
        assert "9 дней" in await figure.locator(".fin-totals-reach").inner_text()
        assert "долг" in await figure.inner_text()
        assert await browser.no_sideways_scroll(page)
        bar = await view.get_by_role("group", name="Период графика").evaluate("e => e.scrollWidth <= e.clientWidth")
        assert bar
        await browser.shot(page, f"fin-totals-{width}")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_period_scopes_the_axis_and_is_remembered(served, chromium):
    await seed()
    page, errors, view, figure = await opened(chromium, served)
    try:
        plot = figure.locator(".fin-lines-plot")
        await view.get_by_role("button", name="За день").click()
        assert await plot.get_attribute("aria-valuemax") == "2"
        assert await figure.locator(".fin-totals-reach").count() == 0
        for name, days in (("За неделю", "8"), ("За месяц", "9"), ("За 3 месяца", "9"), ("За год", "9"), ("За всё время", "9")):
            await view.get_by_role("button", name=name).click()
            assert await plot.get_attribute("aria-valuemax") == days
            assert await figure.locator(".fin-totals-reach").count() == (name not in ("За неделю", "За всё время"))
        await view.get_by_role("button", name="Свой период").click()
        await view.get_by_label("Начало периода").fill(ago(5))
        await view.get_by_label("Конец периода").fill(ago(3))
        assert await plot.get_attribute("aria-valuemax") == "3"
        flat = await key(figure, "EUR")
        assert "без изменений" in flat and "нет данных за период" in await key(figure, "VND")
        await view.get_by_label("Начало периода").fill(ago(1))
        assert "позже" in await view.locator(".fin-period-range").get_by_role("alert").inner_text()
        assert await plot.get_attribute("aria-valuemax") == "3"
        await page.reload()
        await page.wait_for_load_state("networkidle")
        await view.locator(".fin-history-detail > summary").click()
        await view.get_by_role("button", name="Изменение валют, %").click()
        assert await plot.get_attribute("aria-valuemax") == "3"
        assert await view.get_by_label("Начало периода").input_value() == ago(5)
        await view.get_by_label("Начало периода").fill(ago(3))
        chart = view.locator(".fin-totals")
        text = await chart.inner_text()
        assert "остатки известны только за" in text and "выберите период длиннее" in text and ".." not in text
        assert await figure.count() == 0 and (await chart.bounding_box())["height"] < 80
        await view.get_by_label("Начало периода").fill(ago(60))
        await view.get_by_label("Конец периода").fill(ago(40))
        assert "За этот период остатков нет" in await view.locator(".fin-totals").inner_text()
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_tooltip_by_mouse_touch_and_keys_and_hidden_currency(served, chromium):
    await seed()
    page, errors, view, figure = await opened(chromium, served)
    try:
        plot, tip, head = figure.locator(".fin-lines-plot"), figure.locator(".fin-totals-tip"), figure.locator(".fin-totals-caption")
        box, latest = await plot.bounding_box(), await head.inner_text()
        await page.mouse.move(box["x"] + box["width"]*.5, box["y"] + 20)
        text = (await tip.inner_text()).replace("\xa0", " ")
        assert "1 100 USD" in text and "+10 %" in text and "— VND" in text and "Всего" in text
        assert await head.inner_text() == latest  # наведение не двигает шапку
        await page.mouse.move(5, 5)
        assert not await tip.is_visible()
        await plot.dispatch_event("pointerdown", {"pointerType": "touch", "pointerId": 7, "clientX": box["x"], "clientY": box["y"] + 9})
        assert "0 %" in await tip.inner_text() and await head.inner_text() != latest
        await plot.press("End")
        assert "1 200 USD" in (await tip.inner_text()).replace("\xa0", " ")
        assert "UAH -600" in (await plot.get_attribute("aria-valuetext")).replace("\xa0", " ")
        uah = figure.locator('.fin-totals-key[data-key="UAH"]')
        await uah.click()
        assert await uah.get_attribute("aria-pressed") == "false"
        assert await figure.locator('.fin-lines-path[data-slot="2"]').count() == 0
        await browser.window(page, "finance").get_by_role("button", name="Обновить раздел", exact=True).click()
        await page.wait_for_load_state("networkidle")
        assert await uah.get_attribute("aria-pressed") == "false"
        await view.get_by_role("button", name="Таблица и курсы").click()
        table = view.get_by_role("region", name="Остатки по дням таблицей")
        assert await table.locator("tbody tr").count() == 9
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_small_change_does_not_flatten_the_other_lines(served, chromium, monkeypatch):
    async def lookup(base: str, quote: str) -> dict:
        return {"base": base, "quote": quote, "rate": {"USD": "1", "EUR": "1.1", "UAH": "0.025"}.get(base), "gap": False, "reason": None,
                "source": "fixture", "quoted_at": None, "stale": False, "approximate": False}

    monkeypatch.setattr(fx_repo, "lookup", lookup)
    await put("USD", "Карта A", [(n, str(9000 + n)) for n in range(5)])
    await put("UAH", "Чёрная", [(4, "400"), (0, "400000")])  # была мелочью, стала деньгами
    await put("EUR", "Конверт", [(4, "50"), (1, "0")])
    page, errors, view, figure = await opened(chromium, served)
    try:
        euro = figure.locator('.fin-totals-key[data-key="EUR"]')
        assert await euro.get_attribute("aria-pressed") == "false" and "меньше 1 % всех денег" in await key(figure, "EUR")
        assert await figure.locator('.fin-totals-key[data-key="UAH"]').get_attribute("aria-pressed") == "true"
        assert await figure.locator('.fin-lines-path[data-slot="3"]').count() == 0
        await browser.shot(page, "fin-totals-small")
        await euro.click()
        assert await euro.get_attribute("aria-pressed") == "true" and "-100 %" in await key(figure, "EUR")
        assert not errors
    finally:
        await page.context.close()
