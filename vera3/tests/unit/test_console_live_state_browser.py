"""Фоновое обновление пульта меняет только данные: прокрутка, фильтры и набранное остаются."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

STREAM = """window.streams = [];
  window.EventSource = class extends EventTarget {
    constructor(url) { super(); this.url = url; streams.push(this); }
    emit(type, id) { this.dispatchEvent(new MessageEvent(type, {lastEventId: String(id)})); }
    close() { this.closed = true; }
  };
  window.emit = (type, id) => streams.at(-1).emit(type, id);
"""
AT = "2026-12-15T04:00:00"


async def new_page(chromium, served, width):
    context = await chromium.new_context(viewport={"width": width, "height": browser.WIDTHS[width]},
                                         reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.add_init_script(STREAM)
    page = await context.new_page()
    page.set_default_timeout(10000)
    problems: list[str] = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    return context, page, problems


@pytest.mark.parametrize("width", [375, 1280])
async def test_live_event_keeps_inbox_search_filter_and_scroll(served, chromium, width):
    context, page, problems = await new_page(chromium, served, width)
    title = "До события"

    async def inbox(route):
        rows = [{"id": str(i), "source": "gmail", "at": AT, "title": title if i == 0 else f"Письмо {i}",
                 "text": "Текст", "decision": "action", "reason": "Ждут", "importance": 0, "project": "Vera",
                 "topics": [], "context": [], "memory": "", "task": None, "can_create": True} for i in range(40)]
        await route.fulfill(json={
            "sources": [{"id": "gmail", "title": "Почта", "connected": True, "last_at": AT, "count_24h": 3,
                         "detail": "Источник Почта", "link": None}],
            "next": None, "counts": {"pending": 0, "action": 40, "memory": 0, "noise": 0, "work": 0,
                                     "open": 0, "unclaimed": 0, "stuck": 0},
            "items": rows, "automation": {"enabled": True, "detail": "Приём включён"}})

    await context.route(re.compile(r"/console/api/inbox"), inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    await page.goto(f"{served}/console/#inbox")
    inbox_view = browser.view(page, "inbox")
    await inbox_view.get_by_text("До события", exact=True).wait_for()
    await page.evaluate("emit('hello', 1)")
    search = inbox_view.get_by_role("searchbox")
    await search.fill("письмо")
    await inbox_view.locator('[data-filter="action"]').click()
    await inbox_view.locator('[data-filter="action"][aria-pressed=true]').wait_for()
    content = page.locator(".win[data-win='office'] .content")
    await content.evaluate("el => { el.scrollTop = 300; }")
    before = await content.evaluate("el => el.scrollTop")
    assert before > 0
    title = "После события"
    await search.press("End")
    await page.evaluate("emit('change', 2)")
    await inbox_view.get_by_text("После события", exact=True).wait_for()
    assert await search.input_value() == "письмо"
    assert await inbox_view.locator('[data-filter="action"]').get_attribute("aria-pressed") == "true"
    assert abs(await content.evaluate("el => el.scrollTop") - before) < 2
    assert not problems
    await context.close()


async def test_background_agents_refresh_keeps_filters_and_scroll(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    await page.clock.install()
    name = "Атлас"

    async def api(route):
        path = urlsplit(route.request.url).path.split("/api/studio/", 1)[1]
        if path != "team":
            await browser.studio_api(route)
            return
        agents = [{**browser.ATLAS, "agent_def_id": f"agent-{i}", "name": f"Агент {i}"} for i in range(30)]
        agents[0]["name"] = name
        await route.fulfill(content_type="application/json", body=json.dumps({**browser.STUDIO["team"], "agents": agents}))

    await context.route(re.compile(r"/console/api/studio/"), api)
    await page.goto(f"{served}/console/#people")
    pane = browser.window(page, "team")
    await pane.get_by_role("searchbox", name="Поиск агентов").fill("агент")
    await pane.get_by_label("Команда или отдел").select_option("studio")
    await pane.get_by_text("Агент 29").first.wait_for()
    content = pane.locator(".content")
    await content.evaluate("el => { el.scrollTop = 400; }")
    before = await content.evaluate("el => el.scrollTop")
    assert before > 0
    await page.evaluate("document.activeElement.blur()")
    name = "Атлас обновлён"
    await page.clock.run_for(16000)
    await pane.get_by_text("Атлас обновлён").first.wait_for()
    assert await pane.get_by_role("searchbox", name="Поиск агентов").input_value() == "агент"
    assert await pane.get_by_label("Команда или отдел").input_value() == "studio"
    assert abs(await content.evaluate("el => el.scrollTop") - before) < 2
    assert not problems
    await context.close()


async def test_preserve_helper_restores_user_state_after_rerender(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    await page.goto(f"{served}/console/#inbox")
    await page.evaluate("""() => {
      const root = document.createElement('div');
      root.id = 'probe';
      root.innerHTML = `<div id=list style="height:60px;overflow:auto"><div style="height:400px">x</div></div>
        <textarea id=note></textarea><input id=free><details><summary>Ещё</summary>текст</details>
        <select id=pick><option value=a>A</option><option value=b>B</option></select>`;
      document.body.append(root);
      window.probe = root;
    }""")
    await page.locator("#probe #note").fill("черновик")
    await page.locator("#probe #free").fill("абвгд")
    await page.locator("#probe summary").click()
    await page.locator("#probe #pick").select_option("b")
    await page.evaluate("""() => {
      probe.querySelector('#list').scrollTop = 120;
      const free = probe.querySelector('#free');
      free.focus();
      free.setSelectionRange(1, 3);
    }""")
    result = await page.evaluate("""async () => {
      const { preserve } = await import('./static/js/preserve.js');
      const html = probe.innerHTML.replace(' open=""', '');
      preserve(probe, () => { probe.innerHTML = html; });
      const free = probe.querySelector('#free');
      return {
        scroll: probe.querySelector('#list').scrollTop,
        note: probe.querySelector('#note').value,
        free: free.value,
        focused: document.activeElement === free,
        range: [free.selectionStart, free.selectionEnd],
        open: probe.querySelector('details').open,
        pick: probe.querySelector('#pick').value,
      };
    }""")
    assert result == {"scroll": 120, "note": "черновик", "free": "абвгд", "focused": True, "range": [1, 3],
                      "open": True, "pick": "b"}
    assert not problems
    await context.close()
