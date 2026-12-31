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


async def open_history(view) -> None:
    history = view.locator(".fin-history-detail")
    if not await history.evaluate("el => el.open"):
        await history.locator("summary").click()


async def opened(chromium, served, width):
    """Открывает «Финансы» и ждёт, пока закончатся первые фоновые чтения: они перерисовывают график."""
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    await page.wait_for_load_state("networkidle")
    view = browser.window(page, "finance").locator(".fin-page")
    await open_history(view)
    await view.get_by_role("button", name="За год").click()
    accounts = view.get_by_role("button", name="По счетам")
    if await accounts.get_attribute("aria-expanded") != "true":
        await accounts.click()
    await view.get_by_role("group", name="Валюта счетов").get_by_role("button", name="USD", exact=True).click()
    return page, errors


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
    await st.put(balances.STORE, "USD", {"snapshots": usd, "rev": 1})
    await st.put(balances.STORE, "VND", {"snapshots": vnd, "rev": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_balance_lines_per_account(served, chromium, width):
    await seed()
    page, errors = await opened(chromium, served, width)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        charts = view.locator(".fin-lines-accounts .fin-lines-chart")
        await charts.first.wait_for()
        assert await charts.count() == 1
        codes = view.get_by_role("group", name="Валюта счетов")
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
        swatch = usd.get_by_label("Цвет счёта Карта A")
        bounds = await swatch.bounding_box()
        assert bounds and 28 <= bounds["width"] <= 44
        plotted_color = await usd.locator('.fin-lines-path[data-slot="0"]').evaluate(
            "e => getComputedStyle(e).getPropertyValue('--c').trim()"
        )
        assert await swatch.input_value() == plotted_color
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
        # Сохранение сначала меняет линии на месте, затем заменяет весь график.
        savings = usd.get_by_role("button", name="Сбережения")
        savings_line = usd.locator('.fin-lines-path[data-slot="2"]')
        selected_day = int(await plot.get_attribute("aria-valuenow"))
        await redrawn(view, savings.click)
        assert await savings.get_attribute("aria-pressed") == "false"
        assert await savings_line.count() == 0
        assert int(await plot.get_attribute("aria-valuenow")) == selected_day
        await redrawn(view, savings.click)
        assert await savings.get_attribute("aria-pressed") == "true"
        assert await savings_line.count() == 1
        assert int(await plot.get_attribute("aria-valuenow")) == selected_day
        assert await browser.no_sideways_scroll(page)
        await plot.press("ArrowLeft")
        await tip.wait_for()
        assert await plot.evaluate("el => el === document.activeElement")
        assert int(await plot.get_attribute("aria-valuenow")) == selected_day - 1
        assert "Сбережения" in await tip.inner_text()
        await browser.shot(page, f"fin-lines-{width}")
        assert not errors
    finally:
        await page.context.close()


async def redrawn(view, act) -> None:
    """Runs act and waits until the chart element has been rebuilt."""
    await view.locator(".fin-lines-accounts .fin-lines-chart").first.evaluate("el => el.dataset.probe = '1'")
    await act()
    await view.locator(".fin-lines-accounts .fin-lines-chart:not([data-probe])").first.wait_for()


@pytest.mark.asyncio
async def test_balance_lines_keep_picked_day(served, chromium):
    await seed()
    page, errors = await opened(chromium, served, 1280)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        usd = view.get_by_role("figure", name="Остатки счетов в USD")
        plot = usd.locator(".fin-lines-plot")
        await plot.wait_for()
        box = await plot.bounding_box()
        assert box
        await plot.click(position={"x": box["width"]*.3, "y": box["height"]/2})
        await usd.get_by_role("button", name="Карта A").click()
        await page.wait_for_load_state("networkidle")
        head = usd.locator(".fin-lines-head")
        picked = await head.inner_text()
        await plot.press("End")
        latest = await head.inner_text()
        await plot.click(position={"x": box["width"]*.3, "y": box["height"]/2})
        assert await head.inner_text() == picked != latest

        async def same() -> None:
            assert await head.inner_text() == picked
            assert await usd.get_by_role("button", name="Карта A").get_attribute("aria-pressed") == "false"
            assert await usd.locator('.fin-lines-path[data-slot="0"]').count() == 0

        await redrawn(view, lambda: view.get_by_label("Направление", exact=True).select_option("expense"))
        await same()
        await redrawn(view, lambda: browser.window(page, "finance").get_by_role("button", name="Обновить раздел", exact=True).click())
        await same()
        assert not errors
    finally:
        await page.context.close()


async def rates(vnd_age_hours: float | None) -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    from dashboard.console.finance import fx_repo
    from dashboard.console.finance import fx_sources as src

    if vnd_age_hours is not None:
        moment = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=vnd_age_hours)
        await fx_repo.upsert([("USD", "VND", Decimal(26000), src.CURRENCY_API, moment)])


@pytest.mark.asyncio
async def test_main_screen_usd_total_gap_stale_and_other_accounts(served, chromium):
    """«Текущий баланс» — в USD из тех же личных счетов; нет курса — суммы нет; старый курс подписан."""
    await seed()
    page, errors = await opened(chromium, served, 1280)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        aggregate = view.get_by_role("figure", name="Общий баланс в USD")
        compare = view.get_by_role("button", name="Изменение валют, %")
        assert await aggregate.count() == 0  # without FX, do not invent a balance line
        await compare.click()
        figure = view.get_by_role("figure", name="Общий баланс по валютам")
        now = view.get_by_role("region", name="Текущий баланс")
        assert "Нет курса: VND" in await now.inner_text()
        assert await now.locator(".fin-now-total").inner_text() == "—"
        assert await figure.locator(".fin-lines-path").count() == 3  # линиям валют курс не нужен; у USD разрыв
        await compare.click()
        await rates(3)
        await browser.window(page, "finance").get_by_role("button", name="Обновить раздел", exact=True).click()
        await now.locator(".fin-now-total", has_text="126").wait_for()
        text = (await now.locator(".fin-now-total").inner_text()).replace("\xa0", " ")
        assert text.startswith("≈ 6 126")  # 5 052 USD + 27,9 млн VND по 26 000; «Счёт мамы» не входит
        assert "старый" not in await now.inner_text()
        await aggregate.wait_for()
        await aggregate.locator(".fin-lines-plot").press("End")
        assert (await aggregate.locator(".fin-lines-total").inner_text()).replace("\xa0", " ").startswith("≈ 6 126")
        assert await aggregate.locator('.fin-lines-path[data-slot="total"]').count() >= 1
        await compare.click()
        await figure.locator(".fin-lines-plot").press("ArrowLeft")
        assert "по последнему курсу" in await figure.inner_text()
        await view.get_by_role("button", name="Таблица и курсы").click()
        shown = await view.inner_text()
        assert "currency-api" in shown and "не обновился" not in shown
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_main_screen_colour_and_visibility_survive_another_browser(served, chromium):
    await seed()
    page, errors = await opened(chromium, served, 1280)
    try:
        usd = browser.window(page, "finance").locator(".fin-page").get_by_role("figure", name="Остатки счетов в USD")
        await usd.get_by_label("Цвет счёта Сбережения").fill("#ff0000")
        await usd.locator('.fin-lines-path[style*="#ff0000"]').first.wait_for()
        await usd.get_by_role("button", name="Кредитка").click()
        await usd.locator('.fin-lines-key[aria-pressed="false"]', has_text="Кредитка").wait_for()
        assert not errors
    finally:
        await page.context.close()
    other, errors = await opened(chromium, served, 1280)
    try:
        usd = browser.window(other, "finance").locator(".fin-page").get_by_role("figure", name="Остатки счетов в USD")
        await usd.locator('.fin-lines-path[style*="#ff0000"]').first.wait_for()
        assert await usd.get_by_role("button", name="Кредитка").get_attribute("aria-pressed") == "false"
        assert await usd.get_by_role("button", name="Карта A").get_attribute("aria-pressed") == "true"
        assert not errors
    finally:
        await other.context.close()


@pytest.mark.asyncio
async def test_main_screen_picked_day_and_filters_survive_currency_round_trip(served, chromium):
    """Регрессия #290: выбранный день и фильтры живут после смены валюты счетов, обновления и возврата."""
    await seed()
    await rates(3)
    page, errors = await opened(chromium, served, 1280)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        codes = view.get_by_role("group", name="Валюта счетов")
        usd = view.get_by_role("figure", name="Остатки счетов в USD")
        plot = usd.locator(".fin-lines-plot")
        await plot.wait_for()
        box = await plot.bounding_box()
        assert box
        await plot.click(position={"x": box["width"]*.3, "y": box["height"]/2})
        head = usd.locator(".fin-lines-head")
        picked = await head.inner_text()
        await plot.press("End")
        latest = await head.inner_text()
        await plot.click(position={"x": box["width"]*.3, "y": box["height"]/2})
        assert await head.inner_text() == picked != latest
        await view.get_by_label("Направление", exact=True).select_option("expense")
        await view.get_by_label("Счёт", exact=True).select_option("")

        async def same_usd() -> None:
            chart = view.get_by_role("figure", name="Остатки счетов в USD")
            assert await chart.locator(".fin-lines-head").inner_text() == picked
            assert await view.get_by_label("Направление", exact=True).input_value() == "expense"

        await codes.get_by_role("button", name="VND").click()
        await view.get_by_role("figure", name="Остатки счетов в VND").locator(".fin-lines-plot").wait_for()
        await redrawn(view, lambda: browser.window(page, "finance").get_by_role("button", name="Обновить раздел", exact=True).click())
        await view.get_by_role("figure", name="Остатки счетов в VND").wait_for()
        await codes.get_by_role("button", name="USD", exact=True).click()
        await same_usd()
        await view.get_by_label("Направление", exact=True).select_option("")
        assert await view.get_by_label("Направление", exact=True).input_value() == ""
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_failed_save_restores_line_and_keeps_picked_day(served, chromium):
    """Сбой сохранения показа счёта: линия и aria-pressed возвращаются, выбранный день не сбрасывается."""
    await seed()
    page, errors = await opened(chromium, served, 1280)
    try:
        usd = browser.window(page, "finance").locator(".fin-page").get_by_role("figure", name="Остатки счетов в USD")
        plot = usd.locator(".fin-lines-plot")
        await plot.wait_for()
        await page.wait_for_load_state("networkidle")  # первое фоновое чтение перерисовывает график
        box = await plot.bounding_box()
        assert box
        await plot.click(position={"x": box["width"]*.3, "y": box["height"]/2})
        head = usd.locator(".fin-lines-head")
        picked = await head.inner_text()
        await page.route("**/balances/shown", lambda route: route.fulfill(
            status=500, content_type="application/json", body='{"detail":"Не удалось сохранить"}'))
        key = usd.get_by_role("button", name="Сбережения")
        lines = usd.locator('.fin-lines-path[data-slot="2"]')
        before = await lines.count()
        assert before
        await key.click()
        await usd.get_by_role("alert").filter(has_text="Не удалось сохранить").wait_for()
        assert await key.get_attribute("aria-pressed") == "true"
        assert await lines.count() == before
        assert await head.inner_text() == picked
        await page.unroute("**/balances/shown")
        await key.click()
        await usd.locator('.fin-lines-key[aria-pressed="false"]', has_text="Сбережения").wait_for()
        assert await usd.locator('.fin-lines-path[data-slot="2"]').count() == 0
        assert all("500" in str(e) for e in errors)
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_total_counts_an_account_without_data_as_zero(served, chromium):
    """Счёт без единого остатка не прячет общий итог: он считается нулём и подписан."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from dashboard.console.finance import fx_repo
    from dashboard.console.finance import fx_sources as src

    await seed()
    await rates(3)
    await fx_repo.upsert([("EUR", "USD", Decimal("1.1"), src.MONOBANK, datetime.now(UTC).replace(tzinfo=None))])
    await st.put(balances.STORE, "EUR", {"snapshots": [
        {"day": ledger.today().isoformat(), "account": "Евро-карта", "balance": None},
        *({"day": (ledger.today() - timedelta(days=n)).isoformat(), "account": "Конверт", "balance": "100"}
          for n in range(9, 1, -1))], "rev": 1})
    page, errors = await opened(chromium, served, 1280)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Изменение валют, %").click()
        total = view.get_by_role("figure", name="Общий баланс по валютам")
        await total.locator(".fin-lines-plot").press("End")
        now = view.get_by_role("region", name="Текущий баланс")
        assert (await now.locator(".fin-now-total").inner_text()).replace("\xa0", " ").startswith("≈ 6 236")
        text = await now.inner_text()
        assert "≈ 1 счёт с последним известным остатком." in text and "≈ 1 счёт без данных, считается 0." in text
        await view.get_by_role("button", name="Таблица и курсы").click()
        text = await view.locator(".fin-lines-carried").inner_text()
        assert "EUR «Евро-карта» — данных нет, считается 0" in text and "EUR «Конверт» — остаток от" in text
        for _ in range(3):
            await total.locator(".fin-lines-plot").press("ArrowLeft")
        text = await total.inner_text()
        assert "без данных" in text and "последним известным остатком" not in text
        assert await browser.no_sideways_scroll(page)
        await view.get_by_role("button", name="По счетам").click()
        await view.get_by_role("group", name="Валюта счетов").get_by_role("button", name="USD", exact=True).click()
        usd = view.get_by_role("figure", name="Остатки счетов в USD")
        await usd.locator(".fin-lines-plot").press("End")
        assert "≈" not in await usd.locator(".fin-lines-total").inner_text()
        assert not await usd.locator(".fin-lines-carried").is_visible()
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_main_screen_stale_rate_is_labelled(served, chromium):
    await seed()
    await rates(40)
    page, errors = await opened(chromium, served, 1280)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        assert "Курс VND старый: от" in await view.get_by_role("region", name="Текущий баланс").inner_text()
        await view.get_by_role("button", name="Таблица и курсы").click()
        assert "курс не обновился" in await view.inner_text()
        assert not errors
    finally:
        await page.context.close()

@pytest.mark.asyncio
async def test_narrow_money_axis_keeps_ticks_distinct(served, chromium):
    today = ledger.today()
    await st.put(balances.STORE, "USD", {"snapshots": [
        {"day": (today - timedelta(days=2-n)).isoformat(), "account": "Synthetic", "balance": str(-2340+n*10)}
        for n in range(3)], "rev": 1})
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        await page.wait_for_load_state("networkidle")
        view = browser.window(page, "finance").locator(".fin-page")
        await open_history(view)
        aggregate = view.get_by_role("figure", name="Общий баланс в USD")
        await aggregate.wait_for()
        await aggregate.locator(".fin-lines-plot").press("Home")
        assert (await aggregate.locator(".fin-lines-total").inner_text()).replace("\xa0", " ") == "≈ -2 340"
        for width in (320, 375):
            await page.set_viewport_size({"width": width, "height": 740})
            labels = await aggregate.locator(".fin-lines-scale small").all_text_contents()
            assert len(labels) >= 4 and len(labels) == len(set(labels)), labels
            assert all("тыс" in label for label in labels)
            assert any("2,335" in label for label in labels)
            layout = await aggregate.evaluate("""figure => {
                const scale = figure.querySelector('.fin-lines-scale').getBoundingClientRect();
                const plot = figure.querySelector('.fin-lines-plot').getBoundingClientRect();
                const ticks = figure.querySelector('.fin-lines-ticks').getBoundingClientRect();
                const labels = Array.from(figure.querySelectorAll('.fin-lines-scale small'));
                return { scale: scale.toJSON(), plot: plot.toJSON(), ticks: ticks.toJSON(),
                    labels:labels.map(label => ({box:label.getBoundingClientRect().toJSON(), top:label.style.top, label:label.textContent})) };
            }""")
            scale, plot, ticks = (layout[key] for key in ("scale", "plot", "ticks"))
            assert abs(ticks["left"] - plot["left"]) < 1, layout
            for label in layout["labels"]:
                box = label["box"]
                expected = scale["top"] + float(label["top"].rstrip("%")) * scale["height"] / 100
                assert box["left"] >= scale["left"] - 1 and box["right"] <= scale["right"] + 1, layout
                assert abs(box["top"] + box["height"]/2 - expected) < 1, layout
            assert await browser.no_sideways_scroll(page)
        await aggregate.locator(".fin-lines-plot").press("End")
        assert (await aggregate.locator(".fin-lines-total").inner_text()).replace("\xa0", " ") == "≈ -2 320"
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_portfolio_overlays_preserve_total(served, chromium, width):
    await seed()
    await rates(3)
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        await page.wait_for_load_state("networkidle")
        view = browser.window(page, "finance").locator(".fin-page")
        await open_history(view)
        book = view.get_by_role("region", name="Все счета")
        total = view.locator(".fin-now-total")
        before = await total.inner_text()
        line = view.locator(".fin-usd-total .fin-lines-path:not([data-slot=total])")
        card = book.get_by_role("button", name="Карта A", exact=False)
        await card.click()
        assert await card.get_attribute("aria-pressed") == "true"
        assert await line.count() > 0
        await book.get_by_role("button", name="BIDV", exact=False).click()
        assert await line.count() >= 2
        assert await total.inner_text() == before
        assert await view.locator(".fin-change rect").count() > 0
        assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        await book.get_by_role("button", name="Только итог").click()
        assert not await line.count()
        assert not errors
    finally:
        await page.close()
