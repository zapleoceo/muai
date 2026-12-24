"""Значки библиотеки в браузере: запасной рисунок, смена темы и число запросов."""
from __future__ import annotations

import re

import pytest
import test_console_browser as shared
from playwright.async_api import expect
from test_console_library import WEBP, library

served = shared.served
chromium = shared.chromium
__all__ = ["library"]
pytestmark = pytest.mark.asyncio


async def test_every_section_has_an_icon_and_a_missing_file_falls_back(library, served, chromium):
    (library / "graphite" / "tasks-sm-24.webp").write_bytes(WEBP)
    page, _ = await shared.open_console(chromium, served, 1280, "#tasks")
    try:
        item = page.locator(".win.front aside .item")
        await item.first.wait_for()
        missing = await page.evaluate("""async () => {
          const {ICONS} = await import("/console/static/js/library.js");
          const {APPS} = await import("/console/static/js/apps.js");
          return Object.entries(APPS).flatMap(([id, app]) =>
            [`app:${id}`, ...app.sections.map(([key]) => key)]).filter(key => !(key in ICONS));
        }""")
        assert not missing
        # рисунок есть у одного раздела, остальные показывают нарисованный значок
        await page.locator('aside [data-section="tasks"] img').wait_for()
        await page.locator('aside [data-section="inbox"] svg').first.wait_for()
        assert await page.locator("aside [data-section='inbox'] img").count() == 0
    finally:
        await page.context.close()


async def test_a_missing_file_in_one_theme_keeps_the_other_and_is_asked_again(library, served, chromium):
    (library / "aluminum" / "tasks-dashboard-sm-24.webp").write_bytes(WEBP)
    (library / "aluminum" / "inbox-sm-24.webp").write_bytes(WEBP)
    page, _ = await shared.open_console(chromium, served, 1280, "#tasks")
    asked = []
    page.on("request", lambda r: asked.append(r.url) if "/graphite/inbox-sm-24" in r.url else None)
    try:
        item = page.locator('.win.front aside [data-section="inbox"]')
        theme = page.get_by_role("button", name=re.compile("тема", re.I)).first
        await expect(item.locator("svg").first).to_be_visible()
        await theme.click()  # светлый набор: у него файл есть
        await expect(item.locator("img")).to_have_attribute("src", re.compile("library/aluminum/inbox-"))
        await theme.click()  # тёмный запрашивается снова, файла всё ещё нет
        await expect(item.locator("img")).to_have_count(0)
        assert asked
        (library / "graphite" / "inbox-sm-24.webp").write_bytes(WEBP)
        await theme.click()
        await expect(item.locator("img")).to_have_attribute("src", re.compile("library/aluminum/inbox-"))
        await theme.click()
        await expect(item.locator("img")).to_have_attribute("src", re.compile("library/graphite/inbox-"))
    finally:
        await page.context.close()
