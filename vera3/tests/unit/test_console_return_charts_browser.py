"""Возврат на экран после входа, подсказки графиков и размер кнопок на сенсорном экране."""
from __future__ import annotations

import pytest
from test_console_browser import chromium, open_console, served  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_section_bookmarks_survive_login(served, chromium):  # noqa: F811
    page = await chromium.new_page()
    await page.goto(f"{served}/console/")
    assert await page.get_by_text("Войти через Telegram").is_visible()
    context, _ = await open_console(chromium, served, 1280)
    routes = await context.evaluate("""async () => {
      const { APPS } = await import('./static/js/apps.js');
      return Object.values(APPS).flatMap(app => app.sections.map(([key]) => '#' + key));
    }""")
    forgotten = await page.evaluate("""async routes => {
      const link = document.querySelector('a[href=login]');
      link.addEventListener('click', e => e.preventDefault());
      const {returnCard} = await import(document.querySelector('script[type=module]').src);
      return routes.filter(hash => {
        history.replaceState(null, '', hash);
        link.click();
        return returnCard() !== hash || returnCard() !== "";
      });
    }""", routes)
    assert not forgotten


async def test_chart_values_are_named_and_reachable(served, chromium):  # noqa: F811
    page, problems = await open_console(chromium, served, 375, "#sla")
    hit = page.locator(".chart .hit").first
    await hit.wait_for()
    assert await hit.get_attribute("aria-label")
    await hit.focus()
    tip = page.get_by_role("tooltip")
    await tip.wait_for()
    await page.keyboard.press("Escape")
    assert not await tip.is_visible()
    assert await hit.is_visible()
    await page.evaluate("""async () => {
      const {bars} = await import('./static/js/charts.js');
      const chart = bars({items:[{label:'Проект'.repeat(50),value:42,color:'blue'}],caption:'События'});
      chart.id='long-chart';
      document.querySelector('.win .chart').before(chart);
    }""")
    row = page.locator("#long-chart .hit")
    await row.wait_for()
    assert "42" in await row.get_attribute("aria-label")
    await row.focus()
    await tip.wait_for()
    assert await tip.evaluate("el => el.getBoundingClientRect().left >= 0 && el.getBoundingClientRect().right <= innerWidth")
    assert not problems


async def test_touch_targets_keep_the_full_height(served, chromium):  # noqa: F811
    from test_console_browser import console_token, session, studio_api

    context = await chromium.new_context(viewport={"width": 375, "height": 812}, has_touch=True)
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.route("**/console/api/studio/**", studio_api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#summary")
    page.set_default_timeout(10000)
    for section, selector in [
        ("summary", ".desk-gantt .gantt-period button"),
        ("inbox", ".inbox-header > button.primary"),
        ("connectors", ".cn-page :is(.cn-open, .toolbar button)"),
        ("finance", ".fin-tabs button"),
        ("sniffer", ".sn-tabs a"),
    ]:
        await page.evaluate("key => {location.hash = key}", section)
        measured = await page.wait_for_function("""selector => {
            const els = Array.from(document.querySelectorAll(selector));
            const first = els[0];
            if (!first?.offsetWidth || !first.offsetHeight || getComputedStyle(first).visibility !== "visible") return false;
            return els.map(el => el.offsetHeight).filter(Boolean);
        }""", arg=selector)
        sizes = await measured.json_value()
        assert sizes and min(sizes) >= 44, (section, sizes)
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")

