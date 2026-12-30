"""Значки пунктов меню окна «Офис» квадратные в настоящем Chromium на 375/768/1280; общий контракт окон."""
from __future__ import annotations

import pytest
import test_console_browser as shared
from test_console_library import WEBP, library

served = shared.served
chromium = shared.chromium
__all__ = ["library"]
pytestmark = pytest.mark.asyncio

SECTIONS = ("tasks", "prompt-proposals", "agents-live", "broker-subscriptions")
BOX = "el => { const r = el.getBoundingClientRect(); return [Math.round(r.width), Math.round(r.height)]; }"

#: пункты, у которых содержимое вылезает за рамку пункта
OVERLAPS = """items => items.filter(item => item.scrollWidth > item.clientWidth + 1
  || item.scrollHeight > item.clientHeight + 1).map(item => item.dataset.section)"""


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
async def test_section_icons_share_one_size_across_windows(library, served, chromium, width):
    page, problems = await shared.open_console(chromium, served, width)
    try:
        await _paint_library(page, library)
        await page.reload(wait_until="domcontentloaded")
        await page.goto(f"{served}/console/#tasks")
        office = shared.window(page, "office").locator("aside")
        await office.locator('[data-section="prompt-proposals"] img').wait_for(state="attached")
        items = [office.locator(f'[data-section="{key}"] img') for key in ("tasks", "prompt-proposals")]
        for item in items:
            assert await item.is_visible()
            assert await item.evaluate(BOX) == [20, 20]
        assert await shared.no_sideways_scroll(page)
        # пункты меню не выше кнопки разделов с запасом на две строки и не наезжают на подписи
        assert await office.locator(".item").evaluate_all(OVERLAPS) == []
        if width != 375:
            assert await office.locator(".app-heading img").evaluate("el => el.getBoundingClientRect().width") == 30
        await shared.shot(page, f"{width}-office-menu")

        for app, key in (("team", "agents-live"), ("broker", "broker-subscriptions")):
            await page.goto(f"{served}/console/#{key}")
            menu = shared.window(page, app).locator("aside")
            icon = menu.locator(f'[data-section="{key}"] img')
            await icon.wait_for(state="attached")
            assert await icon.evaluate(BOX) == [20, 20]
            assert await menu.locator(".item").evaluate_all(OVERLAPS) == []
            assert await shared.no_sideways_scroll(page)
        # 404 — значки остальных разделов, которых в тестовой библиотеке нет: вместо них рисованные
        assert not [p for p in problems if "404" not in p]
    finally:
        await page.context.close()
