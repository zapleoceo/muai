"""Значки пунктов меню окна «Офис» квадратные в настоящем Chromium на 375/768/1280; соседнее окно не тронуто."""
from __future__ import annotations

import pytest
import test_console_browser as shared
from test_console_library import WEBP, library

served = shared.served
chromium = shared.chromium
__all__ = ["library"]
pytestmark = pytest.mark.asyncio

SECTIONS = ("tasks", "prompt-proposals", "agents-live")
BOX = "el => { const r = el.getBoundingClientRect(); return [Math.round(r.width), Math.round(r.height)]; }"


async def _paint_library(page, folder) -> None:
    names = await page.evaluate("""async keys => {
      const {ICONS} = await import("/console/static/js/library.js");
      return keys.map(key => ICONS[key]);
    }""", [*SECTIONS, "app:office"])
    for theme in ("aluminum", "graphite"):
        for name in names:
            for size in ("sm-24", "sm-48", "sm-64", "64", "128", "256"):
                (folder / theme / f"{name}-{size}.webp").write_bytes(WEBP)


@pytest.mark.parametrize("width", [375, 768, 1280])
async def test_office_menu_icons_are_square_and_other_windows_keep_theirs(library, served, chromium, width):
    page, problems = await shared.open_console(chromium, served, width)
    try:
        await _paint_library(page, library)
        await page.reload(wait_until="domcontentloaded")
        await page.goto(f"{served}/console/#tasks")
        office = shared.window(page, "office").locator("aside")
        await office.locator('[data-section="prompt-proposals"] img').wait_for(state="attached")
        items = [office.locator(f'[data-section="{key}"] img') for key in ("tasks", "prompt-proposals")]
        if width == 375:
            for item in items:
                assert not await item.is_visible()
        else:
            for item in items:
                assert await item.evaluate(BOX) == [20, 20]
            assert await office.locator(".app-heading img").evaluate("el => el.getBoundingClientRect().width") == 30
        await shared.shot(page, f"{width}-office-menu")

        await page.goto(f"{served}/console/#agents-live")
        team = shared.window(page, "team").locator('aside [data-section="agents-live"] img')
        await team.wait_for(state="attached")
        if width != 375:
            assert await team.evaluate(BOX) == [30, 20]
        # 404 — значки остальных разделов, которых в тестовой библиотеке нет: вместо них рисованные
        assert not [p for p in problems if "404" not in p]
    finally:
        await page.context.close()
