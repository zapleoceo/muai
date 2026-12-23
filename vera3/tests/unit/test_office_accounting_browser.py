"""Plan and fact in the card and on the dashboard: read on demand, no sideways scroll of the page."""

# ruff: noqa: F811
import pytest
from test_console_browser import (  # noqa: F401
    chromium,
    no_sideways_scroll,
    open_console,
    served,
    shot,
    window,
)
from test_office_accounting import seed


@pytest.mark.asyncio
@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
@pytest.mark.parametrize("width", [375, 1280])
async def test_plan_and_fact(chromium, served, monkeypatch, width):
    await seed(monkeypatch)
    page, problems = await open_console(chromium, served, width, "#task:main:T-full")
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url) if "office/accounting" in r.url else None)
    try:
        block = page.locator("[data-key='accounting']")
        await block.wait_for()
        assert asked == []
        await block.locator("summary").click()
        await block.get_by_text("меньше на 24\u00a0мин", exact=True).wait_for()
        await block.get_by_text("Распознавание и диспетчер", exact=True).first.wait_for()
        assert len(asked) == 1 and await no_sideways_scroll(page)
        await shot(page, f"accounting-card-{width}")
        await page.evaluate("location.hash='office-telemetry'")
        section = window(page, "office").locator(".od-accounting")
        await section.locator("summary").click()
        await section.get_by_text("Закрыто карточек: 2", exact=False).wait_for()
        await section.locator(".field select").nth(1).select_option("rework")
        await section.get_by_text("Закрыто карточек: 1", exact=False).wait_for()
        assert "T-home" not in await section.inner_text()
        panel = window(page, "office").locator(".od-page")
        assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1") and await no_sideways_scroll(page)
        await shot(page, f"accounting-dashboard-{width}")
        assert not problems
    finally:
        await page.context.close()
