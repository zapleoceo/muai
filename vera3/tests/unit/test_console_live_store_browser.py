"""Числа §13.1 (T1, часть K1) в браузере: доска и входящие на клиентском хранилище.

Первое содержимое ≤1 с при тёплом кеше, фильтр ≤100 мс, изменение на сервере видно ≤2 с без
перезагрузки, сдвиг макета 0, фокус и прокрутка не теряются; по сигналу темы запрашиваются
только изменения (docs/console-live-store.md).
"""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

AT = "2026-12-18T10:00:00"
PROBES = """
window.streams = [];
window.EventSource = class extends EventTarget {
  constructor(url) { super(); this.url = url; streams.push(this); }
  close() { this.closed = true; }
};
window.emit = (type, data, id = 1) => streams.at(-1).dispatchEvent(
  new MessageEvent(type, {data: JSON.stringify(data), lastEventId: String(id)}));
window.cls = 0;
new PerformanceObserver(list => {
  for (const e of list.getEntries()) if (!e.hadRecentInput) {
    // Дашборд лежит под окнами и обновляется сам (K2): его сдвиги владелец не видит.
    const under = x => (x.node?.parentElement ?? x.node)?.closest?.("#launcher");
    if (e.sources.length && e.sources.every(under)) continue;
    window.cls += e.value;
    (window.shifts ||= []).push(e.sources.map(x => (x.node?.className || x.node?.nodeName) + ":" + JSON.stringify([x.previousRect.y, x.currentRect.y, x.previousRect.height, x.currentRect.height])));
  }
}).observe({type: "layout-shift"});
window.firstCard = null;
new MutationObserver((_, observer) => {
  if (document.querySelector("[data-view=tasks] .kcard")) {
    window.firstCard = performance.now();
    observer.disconnect();
  }
}).observe(document, {subtree: true, childList: true});
/** Время от действия до условия, в мс; условие проверяется на каждом кадре. */
window.timeUntil = (act, done) => new Promise((resolve, reject) => {
  const start = performance.now();
  act();
  const check = () => {
    if (done()) resolve(performance.now() - start);
    else if (performance.now() - start > 5000) reject(new Error("не дождались"));
    else requestAnimationFrame(check);
  };
  check();
});
"""


def task(i: int, **extra) -> dict:
    return {"room": "main", "task_id": f"T-{i}", "title": f"Задача {i}", "state": "in_progress",
            "state_label": "в работе", "area": "personal", "project": "Vera", "age_s": 600,
            "created_at": f"2026-12-18T09:{i:02d}:00", "responsible": "Acer", **extra}


async def new_page(chromium, served, width: int):
    context = await chromium.new_context(viewport={"width": width, "height": browser.WIDTHS[width]},
                                         reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.add_init_script(PROBES)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(10000)
    problems: list[str] = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    return context, page, problems


async def test_active_board_finishes_before_background_reads_and_preloads_only_static(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    opened = asyncio.Event()
    release = asyncio.Event()
    requested: list[str] = []

    async def queue(route):
        opened.set()
        await release.wait()
        await route.fulfill(json={"generated_at": AT, "tab": "active", "counts": {}, "cursor": 10,
                                  "items": [task(5)], "done_day": {"all": 0}, "completed_count": 0})

    await context.route("**/api/queue/board", queue)
    page.on("request", lambda req: requested.append(urlsplit(req.url).path))
    await page.add_init_script("""{
      const fetchOriginal = window.fetch.bind(window);
      window.warm = {files: [], active: 0, max: 0};
      window.fetch = async (url, options) => {
        if (options?.priority !== "low") return fetchOriginal(url, options);
        const state = window.warm;
        state.files.push(new URL(url).pathname);
        state.max = Math.max(state.max, ++state.active);
        try { return await fetchOriginal(url, options); }
        finally { state.active--; }
      };
    }""")
    try:
        await page.goto(f"{served}/console/#tasks", wait_until="domcontentloaded")
        await asyncio.wait_for(opened.wait(), timeout=10)
        reload_button = browser.window(page, "office").get_by_role("button", name="Обновить раздел")
        await browser.playwright.expect(reload_button).to_have_attribute("aria-busy", "true")
        assert {path for path in requested if "/api/" in path} <= {
            "/console/api/names", "/console/api/prefs", "/console/api/queue/board", "/console/api/stream",
        }
        assert not any(path.endswith("/shell/desktop.js") for path in requested)
        release.set()
        await browser.view(page, "tasks").locator(".kcard").wait_for()
        await page.wait_for_function("() => window.firstCard !== null")
        await page.locator('.win [data-section="connectors"]').focus()
        await page.wait_for_function("() => warm.files.length === 3 && warm.active === 0")
        assert await reload_button.get_attribute("aria-busy") is None
        assert await page.evaluate("warm.max") == 1
        assert await page.evaluate("warm.files.map(url => url.split('/').at(-1))") == [
            "connections.js", "connectors.css", "vera.css",
        ]
        assert "/console/api/connectors" not in requested
        assert not problems
    finally:
        release.set()
        await context.close()


async def test_window_refresh_waits_for_both_live_and_manual_reads(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    waiting_delta, finish_delta = asyncio.Event(), asyncio.Event()
    waiting_manual, finish_manual = asyncio.Event(), asyncio.Event()
    reads = 0

    async def queue(route):
        nonlocal reads
        reads += 1
        if reads > 1:
            waiting_manual.set()
            await finish_manual.wait()
        await route.fulfill(json={"items": [task(5)], "cursor": 10, "completed_count": 0})

    async def changes(route):
        waiting_delta.set()
        await finish_delta.wait()
        await route.abort()

    await context.route("**/api/queue/board", queue)
    await context.route(re.compile(r"/console/api/queue/changes\?"), changes)
    try:
        await page.goto(f"{served}/console/#tasks")
        await browser.view(page, "tasks").locator(".kcard").wait_for()
        button = browser.window(page, "office").get_by_role("button", name="Обновить раздел")
        busy = browser.window(page, "office").locator('[data-action="refresh"][aria-busy="true"]')
        await busy.wait_for(state="hidden")
        await page.evaluate("emit('hello', {cursor: 10, topics: {tasks: '10'}}, 10)")
        await page.evaluate("emit('change', {topic: 'tasks', cursor: '11'}, 11)")
        await asyncio.wait_for(waiting_delta.wait(), timeout=10)
        await busy.wait_for()
        assert await button.locator("svg").evaluate("icon => getComputedStyle(icon).animationName") == "none"
        await button.click()
        await asyncio.wait_for(waiting_manual.wait(), timeout=10)
        async with page.expect_response("**/api/queue/board"):
            finish_manual.set()
        await browser.playwright.expect(button).to_have_attribute("aria-busy", "true")
        finish_delta.set()
        await busy.wait_for(state="hidden")
        assert reads == 2
        assert not problems
    finally:
        finish_manual.set()
        finish_delta.set()
        await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_board_first_paint_delta_focus_scroll_and_no_shift(served, chromium, width):
    context, page, problems = await new_page(chromium, served, width)
    items = [task(i) for i in range(40)]
    calls: list[str] = []

    async def queue(route):
        await route.fulfill(json={"generated_at": AT, "tab": "active", "counts": {}, "cursor": 10,
                                  "items": items, "done_day": {"all": 0}, "completed_count": 0})

    async def changes(route):
        assert parse_qs(urlsplit(route.request.url).query) == {"since": ["10"], "active_only": ["true"]}
        await route.fulfill(json={"generated_at": AT, "cursor": 11, "full": False, "removed": [],
                                  "items": [task(5, title="Задача 5 б"), task(59, title="Новая")],
                                  "done_day": {"all": 0}, "done_projects": {}, "completed_count": 0})

    await context.route("**/api/queue/board", queue)
    await context.route(re.compile(r"/console/api/queue/changes\?"), changes)
    page.on("request", lambda r: calls.append(r.url.split("/api/")[1]) if "/api/queue" in r.url else None)
    await page.goto(f"{served}/console/#tasks")
    board = browser.view(page, "tasks").locator(".board")
    await board.locator("[data-task='T-39']").wait_for()
    await page.reload()
    await board.locator("[data-task='T-39']").wait_for()
    first = await page.evaluate("window.firstCard")
    assert first is not None and first <= 1000, f"первое содержимое {first} мс"

    await page.evaluate("emit('hello', {cursor: 10, topics: {tasks: '10', inbox: '0', prefs: ''}}, 10)")
    card = board.locator("[data-task='T-5']")
    await card.focus()
    content = page.locator(".win[data-win='office'] .content")
    await content.evaluate("el => { el.scrollTop = Math.min(200, el.scrollHeight - el.clientHeight); }")
    scroll = await content.evaluate("el => el.scrollTop")
    await page.wait_for_load_state("networkidle")  # счётчик в меню приходит отдельным ответом и сдвигает пункты на 4 px
    await page.evaluate("""async () => {
      await document.fonts.ready;
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }""")
    await page.evaluate("""() => {
      window.cls = 0;
      window.shifts = [];
      window.kept = document.querySelector("[data-task='T-5']");
      window.outside = 0;
      new MutationObserver(records => {
        for (const r of records) {
          const node = r.target.nodeType === 1 ? r.target : r.target.parentElement;
          const added = [...r.addedNodes].every(n => n.querySelector?.("[data-task='T-59']"));
          if (r.addedNodes.length && !r.removedNodes.length && added) continue;
          if (!node.closest("[data-task='T-5'], [data-task='T-59'], .count")) window.outside += 1;
        }
      }).observe(document.querySelector(".board"),
        {subtree: true, childList: true, characterData: true, attributes: true});
    }""")
    calls.clear()
    elapsed = await page.evaluate("""() => timeUntil(
      () => emit('change', {topic: 'tasks', cursor: '11'}, 11),
      () => document.querySelector("[data-task='T-5'] .title")?.textContent === 'Задача 5 б'
        && document.querySelector("[data-task='T-59']"))""")
    assert elapsed <= 2000, f"изменение видно через {elapsed} мс"
    await page.wait_for_load_state("networkidle")
    assert calls == ["queue/changes?since=10&active_only=true"], calls
    focus, connected, outside, cls = await page.evaluate("""() => [
      document.activeElement === kept, kept.isConnected, outside, cls]""")
    assert [focus, connected, outside] == [True, True, 0]
    # Chromium reported subpixel noise up to 0.000079 on 29.12.2026.
    assert 0 <= cls < 0.0001, await page.evaluate("window.shifts")
    assert abs(await content.evaluate("el => el.scrollTop") - scroll) < 1
    assert await board.locator("[data-task]").count() == 41
    assert not problems
    await context.close()


async def test_completed_board_loads_pages_on_demand_and_removes_reopened_card(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    archive = [task(i, state="done", state_label="готово") for i in range(26)]
    calls = []
    requests = []
    cursor = "opaque +/cursor"

    async def board(route):
        await route.fulfill(json={"items": [], "cursor": 10, "completed_count": 26,
                                  "done_day": {"all": 1}, "done_projects": {}})

    async def completed(route):
        before = parse_qs(urlsplit(route.request.url).query).get("before", [None])[0]
        calls.append(before)
        if before is None:
            await route.fulfill(json={"items": archive[:25], "next": cursor})
        elif len(calls) == 2:
            await route.fulfill(status=503, json={"detail": "Повторите загрузку"})
        else:
            await route.fulfill(json={"items": archive[24:], "next": None})

    async def changes(route):
        assert parse_qs(urlsplit(route.request.url).query) == {"since": ["10"], "active_only": ["true"]}
        await route.fulfill(json={"items": [task(0)], "removed": [], "cursor": 11,
                                  "completed_count": 25, "done_day": {"all": 1}, "done_projects": {}})

    try:
        await context.route("**/api/queue/board", board)
        await context.route(re.compile(r"/api/queue/completed(?:\?|$)"), completed)
        await context.route(re.compile(r"/api/queue/changes\?"), changes)
        page.on("request", lambda request: requests.append(request.url))
        await page.goto(f"{served}/console/#tasks")
        lane = browser.view(page, "tasks").locator("[data-column=done]")
        await lane.get_by_role("heading", name=re.compile(r"Готово\s*26")).wait_for()
        assert not await lane.locator("[data-task]").count()
        assert calls == [] and not any("tab=done" in request for request in requests)

        await lane.get_by_role("button", name="Загрузить", exact=True).click()
        await lane.locator("[data-task='T-24']").wait_for()
        assert await lane.locator("[data-task]").count() == 25
        await lane.get_by_role("button", name="Загрузить ещё").click()
        await lane.get_by_role("alert").get_by_text("Повторите загрузку").wait_for()
        await lane.get_by_role("button", name="Повторить").click()
        await lane.locator("[data-task='T-25']").wait_for()
        assert calls == [None, cursor, cursor]
        assert await lane.locator("[data-task]").count() == 26
        assert not await lane.get_by_role("button", name="Загрузить ещё").count()

        await lane.locator("[data-task='T-0']").focus()
        await page.evaluate("emit('hello', {cursor: 10, topics: {tasks: '10'}}, 10)")
        async with page.expect_response(re.compile(r"/api/queue/changes\?")):
            await page.evaluate("emit('change', {topic: 'tasks', cursor: '11'}, 11)")
        await lane.get_by_role("heading", name=re.compile(r"Готово\s*25")).wait_for()
        await browser.view(page, "tasks").locator("[data-column=work] [data-task='T-0']").wait_for()
        assert not await lane.locator("[data-task='T-0']").count()
        assert await lane.locator("[data-task]").count() == 25
        assert not problems
    finally:
        await context.close()


async def test_completed_board_refreshes_first_page_after_a_new_completion_during_paging(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    archive = [task(i, state="done", state_label="готово") for i in range(27)]
    calls = []

    async def board(route):
        await route.fulfill(json={"items": [], "cursor": 10, "completed_count": 26,
                                  "done_day": {"all": 1}, "done_projects": {}})

    async def completed(route):
        before = parse_qs(urlsplit(route.request.url).query).get("before", [None])[0]
        calls.append(before)
        if before:
            items, next_cursor = archive[25:26], None
        elif len(calls) == 1:
            items, next_cursor = archive[:25], "tail"
        else:
            items, next_cursor = [archive[26], *archive[:24]], "refreshed-tail"
        await route.fulfill(json={"items": items, "next": next_cursor})

    async def changes(route):
        await route.fulfill(json={"items": [], "removed": [], "cursor": 11, "completed_count": 27,
                                  "done_day": {"all": 2}, "done_projects": {}})

    try:
        await context.route("**/api/queue/board", board)
        await context.route(re.compile(r"/api/queue/completed(?:\?|$)"), completed)
        await context.route(re.compile(r"/api/queue/changes\?"), changes)
        await page.goto(f"{served}/console/#tasks")
        lane = browser.view(page, "tasks").locator("[data-column=done]")
        await lane.get_by_role("button", name="Загрузить", exact=True).click()
        await lane.locator("[data-task='T-24']").wait_for()

        await page.evaluate("emit('hello', {cursor: 10, topics: {tasks: '10'}}, 10)")
        await page.evaluate("emit('change', {topic: 'tasks', cursor: '11'}, 11)")
        await lane.get_by_role("heading", name=re.compile(r"Готово\s*27")).wait_for()
        await lane.get_by_role("button", name="Загрузить ещё").click()
        await lane.locator("[data-task='T-25']").wait_for()
        assert not await lane.locator("[data-task='T-26']").count()
        await lane.get_by_role("button", name="Загрузить ещё").click()
        await lane.locator("[data-task='T-26']").wait_for()
        assert calls == [None, "tail", None]
        assert await lane.locator("[data-task]").count() == 27
        assert not await lane.get_by_role("button", name="Загрузить ещё").count()
        assert not problems
    finally:
        await context.close()


def inbox_rows(title: str = "Письмо 0", extra: list | None = None) -> list[dict]:
    rows = [{"id": str(i), "source": "gmail", "at": AT, "title": title if i == 0 else f"Письмо {i}",
             "text": "Текст", "decision": "action", "reason": "Ждут", "importance": 0, "project": "Vera",
             "topics": [], "context": [], "memory": "", "task": None, "can_create": True}
            for i in range(30)]
    return (extra or []) + rows


@pytest.mark.parametrize("width", [375, 1280])
async def test_inbox_instant_filter_unchanged_refetch_and_held_new_rows(served, chromium, width):
    context, page, problems = await new_page(chromium, served, width)
    state = {"rows": inbox_rows(), "slow": False}
    calls: list[dict] = []

    async def inbox(route):
        query = parse_qs(urlsplit(route.request.url).query)
        calls.append(query)
        body = {"sources": [{"id": "gmail", "title": "Почта", "connected": True, "last_at": AT,
                             "count_24h": 3, "detail": "Источник Почта", "link": None}],
                "next": None, "counts": {"pending": 0, "action": 30, "memory": 0, "noise": 0, "work": 0,
                                         "open": 0, "unclaimed": 0, "stuck": 0},
                "items": [r for r in state["rows"] if not query.get("q") or query["q"][0] in r["title"]],
                "automation": {"enabled": True, "detail": "Приём включён"}}
        etag = str(abs(hash(json.dumps(body, sort_keys=True))))
        if query.get("q") and state["slow"]:
            await asyncio.sleep(1.5)
        if query.get("since") == [etag]:
            await route.fulfill(json={"unchanged": True, "etag": etag})
        else:
            await route.fulfill(json={**body, "etag": etag})

    await context.route(re.compile(r"/console/api/inbox(\?|$)"), inbox)
    await page.goto(f"{served}/console/#inbox")
    view = browser.view(page, "inbox")
    await view.get_by_role("button", name="Лента", exact=True).click()
    await view.locator(".inbox-subject", has_text="Письмо 29").wait_for()
    await page.evaluate("emit('hello', {cursor: 1, topics: {tasks: '1', inbox: '1', prefs: ''}}, 1)")

    # Фильтр: уже загруженные строки прячутся сразу, сервер отвечает позже.
    state["slow"] = True
    elapsed = await page.evaluate("""() => timeUntil(() => {
        const field = document.querySelector("[data-view=inbox] input[type=search]");
        field.value = "Письмо 7";
        field.dispatchEvent(new Event("input", {bubbles: true}));
      }, () => [...document.querySelectorAll("[data-view=inbox] .inbox-item")]
        .filter(el => !el.hidden).length === 1)""")
    assert elapsed <= 100, f"фильтр {elapsed} мс"
    await view.locator(".inbox-subject", has_text="Письмо 29").wait_for(state="detached")
    state["slow"] = False
    await view.get_by_role("searchbox").fill("")
    await view.locator(".inbox-subject", has_text="Письмо 29").wait_for()
    await page.wait_for_load_state("networkidle")

    # Сигнал без изменений: запрос с etag, ответ без тела, DOM не тронут.
    await page.evaluate("""() => {
      window.touched = 0;
      new MutationObserver(r => { window.touched += r.length; })
        .observe(document.querySelector("[data-view=inbox] .inbox-list"),
          {subtree: true, childList: true, characterData: true, attributes: true});
    }""")
    calls.clear()
    async with page.expect_response(re.compile(r"/api/inbox\?.*since=")):
        await page.evaluate("emit('change', {topic: 'inbox', cursor: '2'}, 1)")
    await page.wait_for_load_state("networkidle")
    assert len(calls) == 1 and calls[0]["since"][0]
    assert await page.evaluate("window.touched") == 0

    # Правка строки видна ≤2 с; новая строка при прокрученном списке ждёт под счётчиком.
    content = page.locator(".win[data-win='office'] .content")
    await content.evaluate("el => { el.scrollTop = 300; }")
    scroll = await content.evaluate("el => el.scrollTop")
    assert scroll > 0
    await page.evaluate("window.cls = 0; window.shifts = []")
    state["rows"] = inbox_rows("Письмо 0 изменено", [{**inbox_rows()[1], "id": "new", "title": "Свежее"}])
    elapsed = await page.evaluate("""() => timeUntil(
      () => emit('change', {topic: 'inbox', cursor: '3'}, 1),
      () => [...document.querySelectorAll("[data-view=inbox] .inbox-subject")]
        .some(el => el.textContent === "Письмо 0 изменено"))""")
    assert elapsed <= 2000, f"изменение видно через {elapsed} мс"
    newer = view.locator(".inbox-newer")
    await newer.wait_for()
    assert await newer.inner_text() == "Новых: 1"
    assert not await view.locator(".inbox-subject", has_text="Свежее").count()
    assert abs(await content.evaluate("el => el.scrollTop") - scroll) < 1
    assert await page.evaluate("window.cls") == 0, await page.evaluate("window.shifts")
    await newer.click()
    await view.locator(".inbox-subject", has_text="Свежее").wait_for()
    assert not problems
    await context.close()


async def test_missed_event_is_caught_up_after_reconnect(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    items = [task(i) for i in range(10)]

    async def queue(route):
        await route.fulfill(json={"generated_at": AT, "tab": "active", "counts": {}, "cursor": 10,
                                  "items": items, "done_day": {"all": 0}, "completed_count": 0})

    await context.route("**/api/queue/board", queue)
    await page.goto(f"{served}/console/#tasks")
    board = browser.view(page, "tasks").locator(".board")
    await board.locator("[data-task='T-9']").wait_for()
    await page.evaluate("emit('hello', {cursor: 10, topics: {tasks: '10', inbox: '0', prefs: ''}}, 10)")
    # Событие произошло, пока потока не было: сигнал о нём не придёт никогда.
    items[7] = task(7, title="Пропущено")
    await page.evaluate("streams[0].onerror()")
    await page.locator("html").evaluate("""async () => {
      while (streams.length < 2) await new Promise(r => setTimeout(r, 50));
    }""")
    elapsed = await page.evaluate("""() => timeUntil(
      () => emit('hello', {cursor: 10, topics: {tasks: '10', inbox: '0', prefs: ''}}, 10),
      () => document.querySelector("[data-task='T-7'] .title")?.textContent === 'Пропущено')""")
    assert elapsed <= 2000
    assert not problems
    await context.close()


async def test_foreign_change_keeps_inbox_filter_draft_focus_and_scroll(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    state = {"rows": inbox_rows()}

    async def inbox(route):
        query = parse_qs(urlsplit(route.request.url).query)
        rows = [r for r in state["rows"] if not query.get("q") or query["q"][0] in r["title"]]
        await route.fulfill(json={
            "sources": [{"id": "gmail", "title": "Почта", "connected": True, "last_at": AT, "count_24h": 3,
                         "detail": "Источник Почта", "link": None}],
            "next": None, "counts": {"pending": 0, "action": 30, "memory": 0, "noise": 0, "work": 0,
                                     "open": 0, "unclaimed": 0, "stuck": 0},
            "items": rows, "etag": str(len(json.dumps(rows))) + rows[0]["title"] if rows else "0",
            "automation": {"enabled": True, "detail": "Приём включён"}})

    await context.route(re.compile(r"/console/api/inbox(\?|$)"), inbox)
    await page.goto(f"{served}/console/#inbox")
    view = browser.view(page, "inbox")
    await view.get_by_role("button", name="Лента", exact=True).click()
    await view.locator(".inbox-subject", has_text="Письмо 29").wait_for()
    await page.evaluate("emit('hello', {cursor: 1, topics: {tasks: '1', inbox: '1', prefs: ''}}, 1)")
    await view.locator('[data-filter="action"]').click()
    search = view.get_by_role("searchbox")
    await search.fill("Письмо")
    await page.wait_for_load_state("networkidle")
    await search.evaluate("el => { el.focus({preventScroll: true}); el.setSelectionRange(2, 4); }")
    content = page.locator(".win[data-win='office'] .content")
    await content.evaluate("el => { el.scrollTop = 200; }")
    scroll = await content.evaluate("el => el.scrollTop")
    state["rows"] = inbox_rows("Письмо 0 чужая правка")
    await page.evaluate("emit('change', {topic: 'inbox', cursor: '2'}, 1)")
    await view.locator(".inbox-subject", has_text="Письмо 0 чужая правка").wait_for(state="attached")
    assert await view.locator('[data-filter="action"]').get_attribute("aria-pressed") == "true"
    assert await search.input_value() == "Письмо"
    assert await search.evaluate("el => document.activeElement === el && el.selectionStart === 2 && el.selectionEnd === 4")
    assert abs(await content.evaluate("el => el.scrollTop") - scroll) < 1
    assert not problems
    await context.close()
