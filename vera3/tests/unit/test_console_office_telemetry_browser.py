"""Test the real Office #office-telemetry entry point at desktop and phone widths."""

# ruff: noqa: F811
import re

import pytest
from test_console_browser import chromium, open_console, served, window  # noqa: F401
from test_console_office_telemetry import seed_telemetry


@pytest.mark.asyncio
@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
@pytest.mark.parametrize("width", [375, 1280])
async def test_office_telemetry_route(chromium, served, monkeypatch, width):
    await seed_telemetry(monkeypatch)
    page, problems = await open_console(chromium, served, width)
    try:
        await page.evaluate("location.hash='office-telemetry'")
        panel = window(page, "office").locator(".od-page")
        await panel.get_by_role("heading", name="Дашборд Офиса").wait_for()
        await panel.get_by_role("heading", name="Гант исполнителей").wait_for()
        assert await panel.locator(".od-volume-svg").count() == 2
        assert await panel.get_by_text(re.compile("null|false|undefined")).count() == 0
        assert await panel.locator('[data-period-delta="inbox"]').text_content() == "0"
        assert await panel.locator('[data-period-delta="tasks"]').text_content() == "0"
        assert await panel.get_by_text("Неполное покрытие", exact=False).count() == 2
        assert (
            await panel.locator(".od-queue-line").count() == 0
        )  # the two snapshots are separated by a gap
        assert await panel.locator(".od-queue-point").count() == 4
        assert (
            await panel.locator(
                '.od-lease[data-start="2026-12-23T06:00:00.000+00:00"]'
            ).count()
            == 1
        )
        assert (
            await panel.locator(
                '.od-lease[data-end="2026-12-23T12:00:00.000+00:00"]'
            ).count()
            == 1
        )
        await panel.get_by_text("Автор не зафиксирован", exact=True).wait_for()
        assert not await panel.get_by_text("raw-private-title").count()
        await panel.get_by_role("button", name="7 дней", exact=True).click()
        await panel.get_by_role("heading", name="Вопросы к вам").wait_for()
        assert (
            await panel.get_by_role("button", name="7 дней", exact=True).get_attribute(
                "aria-pressed"
            )
            == "true"
        )
        assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert not problems
    finally:
        await page.context.close()
