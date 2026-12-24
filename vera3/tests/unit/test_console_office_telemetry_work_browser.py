"""The Office Gantt keeps card ownership and recorded runs apart on a phone and on a desktop."""

# ruff: noqa: F811
import pytest
from test_console_browser import (  # noqa: F401
    chromium,
    open_console,
    served,
    shot,
    window,
)
from test_console_office_telemetry_work import seed_work


@pytest.mark.asyncio
@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
@pytest.mark.parametrize("width", [320, 1280])
async def test_gantt_shows_ownership_and_work_separately(chromium, served, monkeypatch, width):
    await seed_work(monkeypatch)
    page, problems = await open_console(chromium, served, max(width, 375))
    try:
        await page.set_viewport_size({"width": width, "height": 800})
        await page.evaluate("location.hash='office-telemetry'")
        panel = window(page, "office").locator(".od-page")
        gantt = panel.locator(".od-gantt")
        await gantt.wait_for()
        await gantt.locator(".od-gantt-legend").get_by_text("Владение задачей", exact=True).wait_for()

        def lane(agent: str):
            return gantt.locator(f'[data-agent="{agent}"]')

        dot = lane("Дот")
        assert (await dot.locator(".od-lease").get_attribute("aria-label")).startswith("Владение задачей:")
        await dot.get_by_text("нет данных о времени работы").wait_for()
        assert await dot.locator(".od-work-lane").count() == 0
        server = lane("Claude, сервер")
        assert await server.locator('.od-work[data-state="confirmed"]').count() == 1
        assert await server.locator('.od-work[data-state="running"]').count() == 0
        seen = await server.locator('.od-work[data-state="observed"]').get_attribute("aria-label")
        assert seen.startswith("От постановки до последней отметки") and "не записаны" in seen
        total = await server.locator(".od-work-total").text_content()
        assert total.startswith("Работа: 1 ч ·")
        assert await server.locator(".od-work-seen").text_content() == (
            "От постановки до последней отметки (включает очередь): 14 мин")
        manager = lane("Менеджер проекта")
        assert await manager.locator(".od-work-model").text_content() == "Время ответа модели: 20 с, запросов 2"
        assert await manager.locator(".od-work-total").count() == 0
        points = manager.locator('.od-work[data-state="sent"]')
        assert await points.count() == await manager.locator(".od-work").count() == 2
        assert (await points.first.bounding_box())["width"] <= 13
        assert (await points.first.get_attribute("aria-label")).endswith("время ответа 12 с, начало не записано")
        asked = lane("ОТК").locator('.od-work[data-state="sent"]').first
        assert (await asked.get_attribute("aria-label")).endswith("время ответа неизвестно")
        await gantt.locator(".od-gantt-legend").get_by_text("Отправлен запрос к модели", exact=True).wait_for()
        await server.get_by_text("прогоны Брокера, внутри модель и инструменты", exact=False).wait_for()
        old = lane("broker-codex")
        assert (await old.locator(".od-work-total").text_content()).startswith("Работа: время неизвестно ·")
        assert await old.locator(".od-work-wait").text_content() == (
            "Интервал от постановки до получения результата (включает очередь): 40 мин")
        waited = old.locator('.od-work[data-state="waited"]')
        assert "начало и конец работы не записаны" in await waited.get_attribute("aria-label")
        assert await old.locator('.od-work[data-state="confirmed"]').count() == 0
        unknown = old.locator('.od-work[data-state="unknown"]')
        assert "не записаны" in await unknown.get_attribute("aria-label")
        assert (await unknown.bounding_box())["width"] <= 13
        assert await lane("Финансист").locator(".od-lease").count() == 0
        assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        await panel.locator(".od-gantt-card").scroll_into_view_if_needed()
        await shot(page, f"gantt-{width}")
        await gantt.evaluate("el => el.scrollIntoView({block: 'start'})")
        await shot(page, f"gantt-{width}-legend")
        assert not problems
    finally:
        await page.context.close()
