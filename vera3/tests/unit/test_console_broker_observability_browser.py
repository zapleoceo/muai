"""The live request table and its details in the owner window."""
from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio

ROW = {"ref": "job-4", "request_id": "job-4", "state": "ok", "project": "vera",
       "provider": "codex-sub", "model": "test-model", "kind": "job",
       "created_at": "2026-12-10T10:00:00", "cost_usd": 0, "capability": "embedding"}


@pytest.mark.parametrize("width", [375, 1280])
async def test_broker_observability_views(served, chromium, sqlite_db, width):
    page, errors = await shared.open_console(chromium, served, width, "#broker-requests")
    seen = []

    async def data(route):
        url = urlsplit(route.request.url)
        path = url.path.removeprefix("/console/api/studio/broker/")
        query = parse_qs(url.query)
        seen.append((path, query))
        if path == "requests":
            result = {"items": [ROW], "next_page": None if query.get("page") else 1}
        elif path == "requests/job-4":
            result = {
                "summary": {**ROW, "model_served": "served-model"},
                "job": {"id": 4, "status": "done", "retry_count": 0, "route": {
                    "queue": "agent.office.qa", "version": 3,
                    "chosen": {"provider": "codex-sub", "model": "selected-model"},
                    "steps": [
                        {"provider": "openrouter", "model": "timed-out-model", "outcome": "timeout", "ms": 20},
                        {"provider": "codex-sub", "model": "selected-model", "outcome": "ok", "ms": 8},
                    ],
                    "plan": {"deadline_ms": 90000, "steps": [
                        {"provider": "openrouter", "model": "timed-out-model", "timeout_ms": 45000, "tier": "free"},
                        {"provider": "codex-sub", "model": "pinned-model", "timeout_ms": 60000, "follow_latest": True},
                    ]},
                    "skipped_steps": [
                        {"provider": "opencode-sub", "model": "go-model", "timeout_ms": 1800000,
                         "reason": "dispatcher_quick"},
                        {"provider": "codex-sub", "model": "text-only-model", "reason": "media_capability"},
                    ],
                }},
                "attempts": [] if width == 375 else [{"model": "confirmed-model", "status": "ok"}],
            }
        else:
            result = {"by_status": {"pending": 2, "running": 1}}
        await route.fulfill(json=result)

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    page.set_default_timeout(8000)
    await page.get_by_role("heading", name="Запросы").wait_for()
    table = page.get_by_role("table", name="Запросы Брокера")
    assert await page.locator(".breq-form").count() == 0
    for column, caption, value in [
        ("ID запроса", "ID запроса", "job-4"),
        ("Проект", "Проект", "vera"),
        ("Время ответа", "Время ответа, мс от", "100"),
    ]:
        await table.get_by_role("button", name=column, exact=True).click()
        menu = page.get_by_role("dialog", name=column, exact=True)
        await menu.get_by_label(caption, exact=True).fill(value)
        await menu.get_by_role("button", name="Применить").click()
        await menu.wait_for(state="hidden")
    await table.get_by_role("button", name="Режим запуска", exact=True).click()
    menu = page.get_by_role("dialog", name="Режим запуска")
    await menu.get_by_label("Режим запуска", exact=True).select_option(label="Фоновое задание")
    await menu.get_by_role("button", name="Применить").click()
    await page.locator("a.bo-export[href*='request_id=job-4']").wait_for()
    await table.get_by_role("button", name="Провайдер", exact=True).click()
    await page.get_by_role("dialog", name="Провайдер").get_by_role("button", name="По убыванию ↓").click()
    assert await table.get_by_role("columnheader", name="Провайдер").get_attribute("aria-sort") == "descending"
    await page.get_by_role("button", name="Следующая страница").click()
    await page.get_by_role("button", name="С начала").wait_for()
    assert any(q.get("page") == ["1"] and q.get("sort") == ["provider"] and q.get("project_name") == ["vera"]
               and q.get("latency_min") == ["100"] and q.get("request_kind") == ["job"]
               for path, q in seen if path == "requests")
    await table.get_by_role("button", name="job-4", exact=True).click()
    drawer = page.get_by_role("complementary", name="job-4")
    await drawer.get_by_text("Версия цепочки", exact=True).wait_for()
    if width == 375:
        assert await drawer.get_by_role("heading", name="Попытки", exact=True).count() == 0
    else:
        await drawer.get_by_text("confirmed-model").wait_for()
    assert await drawer.get_by_text("Версия цепочки", exact=True).evaluate(
        "element => element.nextElementSibling.textContent"
    ) == "3"
    assert await drawer.get_by_text("Модель в журнале", exact=True).evaluate(
        "element => element.nextElementSibling.textContent"
    ) == "test-model"
    for value in ("agent.office.qa", "served-model", "selected-model"):
        await drawer.locator(".breq-facts").get_by_text(value, exact=True).wait_for()
    plan = drawer.get_by_role("region", name="Кандидаты маршрута")
    assert await plan.locator(".breq-attempt strong").all_text_contents() == [
        "timed-out-model", "Запасная модель pinned-model",
    ]
    assert "Бюджет маршрута 90 000 мс" in (await plan.inner_text()).replace("\xa0", " ")
    planned_step = plan.locator(".breq-attempt").filter(has_text="timed-out-model")
    assert "Тайм-аут 45 000 мс" in (await planned_step.inner_text()).replace("\xa0", " ")
    await planned_step.get_by_text("Бесплатный уровень").wait_for()
    await plan.get_by_text("Автообновление модели").wait_for()
    skipped_go = drawer.locator(".breq-attempt").filter(has_text="go-model")
    await skipped_go.get_by_text("Пропущен при быстрой проверке").wait_for()
    assert "Тайм-аут по настройке 1 800 000 мс" in (await skipped_go.inner_text()).replace("\xa0", " ")
    skipped_media = drawer.locator(".breq-attempt").filter(has_text="text-only-model")
    await skipped_media.get_by_text("Модель не поддерживает тип вложения").wait_for()
    await drawer.locator(".breq-attempt").filter(has_text="timed-out-model").get_by_text("Время 20 мс").wait_for()
    await drawer.get_by_text("Фоновое задание", exact=True).wait_for()
    await drawer.get_by_text("Векторизация", exact=True).wait_for()
    assert await table.is_visible()
    assert await drawer.evaluate("""element => {
      const cell = Number.parseFloat(getComputedStyle(element.parentElement).gridTemplateColumns.split(' ').at(-1));
      return Math.abs(element.getBoundingClientRect().width - cell) < 2;
    }""")
    await shared.shot(page, f"{width}-broker-request-details")
    if width == 1280:
        left, right = await table.bounding_box(), await drawer.bounding_box()
        assert right["x"] > left["x"]
        assert right["width"] >= 300
        await page.set_viewport_size({"width": 700, "height": 840})
        await page.wait_for_function("""() => {
          const drawer = document.querySelector('.breq-drawer');
          const area = drawer.closest('.content').getBoundingClientRect();
          const heading = drawer.querySelector('h2').getBoundingClientRect();
          return !drawer.hidden && Math.abs(drawer.getBoundingClientRect().width - drawer.parentElement.clientWidth) < 2
            && heading.top >= area.top - 2 && heading.bottom < area.bottom;
        }""")
        await drawer.get_by_text("confirmed-model").wait_for()
        await shared.shot(page, "700-broker-request-details-after-resize")
    await page.get_by_role("button", name="Закрыть карточку").click()
    assert await drawer.is_hidden()
    assert await table.get_by_role("button", name="job-4", exact=True).evaluate(
        "element => element === document.activeElement"
    )
    assert await page.locator("[data-section=broker-audit],[data-section=broker-holds],"
                              "[data-section=broker-settings],[data-section=jobs]").count() == 0
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_request_scroll_works_above_and_over_table(served, chromium, sqlite_db, width):
    page, errors = await shared.open_console(chromium, served, width, "#broker-requests")
    kinds = ["job", "direct", "agent", "other"]
    items = [{**ROW, "ref": f"job-{i}", "request_id": f"job-{i}", "kind": kinds[i % len(kinds)]}
             for i in range(40)]

    async def data(route):
        path = urlsplit(route.request.url).path
        result = {"items": items, "next_page": None} if path.endswith("/requests") else {"by_status": {}}
        await route.fulfill(json=result)

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    table = page.get_by_role("table", name="Запросы Брокера")
    await table.get_by_role("columnheader", name="Режим запуска").wait_for()
    for name in ["Фоновое задание", "Запрос без очереди", "Запуск агента", "Другой режим"]:
        await table.get_by_text(name, exact=True).first.wait_for()
    for viewport in ((320, 375) if width == 375 else (768, 1280)):
        await page.set_viewport_size({"width": viewport, "height": shared.WIDTHS.get(viewport, 700)})
        await table.locator("thead").evaluate("el=>el.scrollIntoView({block:'start'})")
        assert await table.evaluate("el=>el.scrollWidth<=el.parentElement.clientWidth+1")
        await shared.shot(page, f"broker-list-{viewport}")
    wide = page.get_by_role("button", name="Широкая таблица")
    await wide.click()
    top = page.get_by_role("region", name="Горизонтальная прокрутка таблицы")
    scroller = page.get_by_role("region", name="Таблица запросов", exact=True)
    await top.wait_for()
    await top.evaluate("element => { element.scrollLeft = 40; }")
    await page.wait_for_function("() => document.querySelector('.breq-scroll').scrollLeft === 40")
    await scroller.evaluate("element => { element.scrollLeft = 0; }")
    await page.wait_for_function("() => document.querySelector('.breq-top-scroll').scrollLeft === 0")

    row = table.get_by_role("button", name="job-4", exact=True)
    await row.scroll_into_view_if_needed()
    await row.hover()
    before = await scroller.evaluate("element => element.closest('.content').scrollTop")
    await page.mouse.wheel(0, 300)
    await page.wait_for_function("before => document.querySelector('.breq-scroll').closest('.content').scrollTop > before",
                                 arg=before)
    await wide.click()
    await top.wait_for(state="hidden")
    assert await table.evaluate("el=>el.scrollWidth<=el.parentElement.clientWidth+1")
    assert not errors
    await page.context.close()


async def test_request_table_updates_with_selected_details_and_unapplied_filter(served, chromium, sqlite_db):
    page, errors = await shared.open_console(chromium, served, 1280, "#broker-requests")
    changed = False
    queries = []

    async def data(route):
        url = urlsplit(route.request.url)
        path = url.path.removeprefix("/console/api/studio/broker/")
        job = {**ROW, "state": "ok" if changed else "running"}
        if path == "requests":
            queries.append(parse_qs(url.query))
            new = {**ROW, "ref": "job-5", "request_id": "job-5", "state": "pending"}
            result = {"items": [new, job] if changed else [job], "next_page": None}
        elif path == "requests/job-4":
            result = {"summary": job, "job": None, "attempts": []}
        else:
            result = {"by_status": {}}
        await route.fulfill(json=result)

    await page.clock.install()
    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    row = page.get_by_role("button", name="job-4", exact=True)
    await row.click()
    drawer = page.get_by_role("complementary", name="job-4")
    await drawer.get_by_text("В работе").wait_for()
    await page.get_by_role("table", name="Запросы Брокера").get_by_role("button", name="ID запроса", exact=True).click()
    menu = page.get_by_role("dialog", name="ID запроса")
    draft = menu.get_by_label("ID запроса", exact=True)
    await draft.fill("не применено")
    changed = True
    await page.clock.fast_forward(5_100)
    await page.locator('.breq-table tbody tr[data-key="job-5"]').wait_for()
    assert await page.locator(".breq-table tbody tr[data-key]").first.get_attribute("data-key") == "job-5"
    assert await draft.input_value() == "не применено"
    assert await draft.evaluate("element => element === document.activeElement")
    assert all(q.get("sort") == ["time"] and q.get("dir") == ["desc"] and "request_id" not in q for q in queries)
    await menu.get_by_role("button", name="Закрыть", exact=True).click()
    await drawer.get_by_text("Успешно").wait_for()
    assert not errors
    await page.context.close()
