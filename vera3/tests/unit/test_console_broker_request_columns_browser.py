"""Column preferences are local; server filters and ordering cover the complete request journal."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as shared
from playwright.async_api import expect
from test_console_broker_observability_browser import ROW

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_columns_filters_sort_and_preferences(served, chromium, width):
    page, errors = await shared.open_console(chromium, served, width, "#broker-requests")
    queries = []
    missing = {**ROW, "ref": "job-5", "request_id": "job-5", "cost_usd": None, "tokens_in": None,
               "tokens_out": None, "latency_ms": None}
    zero = {**ROW, "tokens_in": 0, "tokens_out": 0, "latency_ms": 0}

    async def data(route):
        path = urlsplit(route.request.url).path
        query = parse_qs(urlsplit(route.request.url).query)
        if path.endswith("/requests"):
            queries.append(query)
            result = {"items": [zero] if query.get("cost_min") else [zero, missing],
                      "next_page": None if query.get("page") else 1}
        elif path.endswith("/requests/job-4"):
            result = {"summary": zero, "job": None, "attempts": []}
        else:
            result = {"by_status": {"pending": 3, "running": 1}}
        await route.fulfill(json=result)

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    table = page.get_by_role("table", name="Запросы Брокера")
    await expect(table.locator('[data-key="job-5"] td[data-column=cost]')).to_have_text("—")
    await expect(table.locator('[data-key="job-4"] td[data-column=tokens]')).to_have_text("0")
    await expect(table.locator('[data-key="job-4"] td[data-column=latency]')).to_have_text("0 мс")

    async def menu(name):
        await table.get_by_role("button", name=name, exact=True).click()
        return page.get_by_role("dialog", name=name, exact=True)

    time = await menu("Время")
    await time.get_by_label("С даты").fill("2026-12-01")
    await time.get_by_label("По дату").fill("2026-12-27")
    await time.get_by_role("button", name="Применить").click()
    cost = await menu("Стоимость")
    await cost.get_by_label("Стоимость, USD от").fill("0")
    await cost.get_by_label("Стоимость, USD до").fill("0")
    await shared.shot(page, f"broker-column-filter-{width}")
    await cost.get_by_role("button", name="Применить").click()
    cost = await menu("Стоимость")
    await cost.get_by_role("button", name="По возрастанию ↑").click()
    await expect(table.locator('th[data-column=cost]')).to_have_attribute("aria-sort", "ascending")
    await page.get_by_role("button", name="Следующая страница").click()
    await page.get_by_role("button", name="С начала").wait_for()
    assert any(q.get("page") == ["1"] and q.get("sort") == ["cost"] and q.get("dir") == ["asc"]
               and q.get("cost_min") == ["0"] and q.get("cost_max") == ["0"]
               and q.get("from") == ["2026-12-01"] and q.get("to") == ["2026-12-27"] for q in queries)
    csv = parse_qs(urlsplit(await page.locator("a.bo-export").get_attribute("href")).query)
    assert csv["cost_max"] == ["0"] and csv["sort"] == ["cost"] and "page" not in csv

    await page.get_by_role("button", name="Колонки", exact=True).click()
    picker = page.get_by_role("dialog", name="Колонки таблицы")
    await shared.shot(page, f"broker-column-picker-{width}")
    for checkbox in await picker.get_by_role("checkbox").all():
        if await checkbox.get_attribute("name") != "model":
            await checkbox.uncheck()
    await picker.get_by_role("button", name="Готово", exact=True).click()
    await expect(table.locator("thead th:visible")).to_have_count(1)
    await expect(table.locator("tbody tr[data-key] td")).to_have_count(1)
    await expect(page.get_by_role("button", name="Стоимость · фильтр ↑")).to_be_visible()
    await table.get_by_role("button", name="Открыть запрос job-4").click()
    drawer = page.get_by_role("complementary", name="job-4")
    await expect(drawer).to_be_visible()
    await drawer.get_by_role("button", name="Закрыть карточку").click()
    await page.get_by_role("button", name="Стоимость · фильтр ↑").click()
    await page.get_by_role("dialog", name="Стоимость").get_by_role("button", name="Очистить").click()
    await expect(page.locator("a.bo-export")).not_to_have_attribute("href", re.compile("cost_min"))
    await page.get_by_role("button", name="Сбросить фильтры").click()
    await expect(page.get_by_role("button", name="Сбросить фильтры")).to_be_hidden()
    await page.reload()
    await expect(table.locator("thead th:visible")).to_have_count(1)
    await expect(table.get_by_role("button", name="Модель", exact=True)).to_be_visible()
    await page.get_by_role("button", name="Колонки", exact=True).click()
    picker = page.get_by_role("dialog", name="Колонки таблицы")
    await picker.get_by_role("checkbox", name="Модель", exact=True).uncheck()
    await expect(picker.get_by_role("button", name="Готово")).to_be_disabled()
    await picker.get_by_role("button", name="Все колонки").click()
    await picker.get_by_role("button", name="Готово").click()
    await expect(table.locator("thead th:visible")).to_have_count(10)
    # A queue drill-down covers both background jobs and agent executions.
    run_mode = await menu("Режим запуска")
    await run_mode.get_by_label("Режим запуска").select_option(label="Все задания очереди")
    await run_mode.get_by_role("button", name="Применить").click()
    await expect(page.locator("a.bo-export")).to_have_attribute("href", re.compile("type=job"))
    assert "request_kind" not in parse_qs(urlsplit(await page.locator("a.bo-export").get_attribute("href")).query)
    await page.get_by_role("button", name="Сбросить фильтры").click()
    assert await shared.no_sideways_scroll(page)
    if width == 375:
        # The stacked row must include its label and complete value, not a fixed-height clipped cell.
        assert await table.locator("tbody tr[data-key]").first.evaluate("""row =>
            [...row.querySelectorAll('td')].every(cell => cell.scrollHeight <= cell.clientHeight + 1)
        """)
    await shared.shot(page, f"broker-column-controls-{width}")
    assert not errors
    await page.context.close()
