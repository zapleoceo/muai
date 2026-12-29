"""Inbox project selectors and live task board search."""
import asyncio
from contextlib import suppress
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import expect
from test_console_live_store_browser import new_page, task

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_inbox_type_and_project(chromium, served, width):
    context, page, problems = await new_page(chromium, served, width)
    catalog = [{"key": "sim", "label": "SIM", "area": "work", "aliases": []},
               {"key": "vera", "label": "Вера", "area": "personal", "aliases": ["muai"]}]
    await context.route("**/api/office-projects", lambda r: r.fulfill(json={"projects": catalog}))
    requests = []

    async def respond(route):
        requests.append(parse_qs(urlsplit(route.request.url).query))
        await route.fulfill(json={"items": [], "counts": {"open": 0}, "restricted_work": True,
                                  "sources": [], "owners": {}, "projects": ["Vera", "SIM"],
                                  "next": None, "automation": {"enabled": True}, "sla": {}})

    await context.route("**/api/inbox?**", respond)
    try:
        await page.goto(f"{served}/console/#inbox")
        view = browser.view(page, "inbox")
        await view.get_by_role("button", name="Фильтры", exact=True).click()
        area = view.get_by_label("Тип", exact=True)
        project = view.get_by_label("Проект", exact=True)
        await area.select_option("work")
        async with page.expect_response(lambda response: parse_qs(urlsplit(response.url).query).get("project") == ["sim"]):
            await project.select_option("sim")
        await view.get_by_text("Нет входящих по выбранным условиям.", exact=True).wait_for()
        assert any(p.get("area") == ["work"] and p.get("project") == ["sim"] for p in requests)
        await area.select_option("personal")
        await expect(project).to_have_value("")
        await project.select_option("vera")
        assert not problems
    finally:
        await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_board_search_debounces_and_finds_archived_tasks(chromium, served, width):
    context, page, problems = await new_page(chromium, served, width)
    active = task(1, title="Открытая карточка")
    archived = task(2, title="Давно закрытая карточка", state="done", closed_24h=False)
    cancelled = task(4, title="Давно отменённая карточка", state="cancelled",
                     board_stage="done", state_label="отменена", closed_24h=False)
    calls = []
    stale_started, release_stale = asyncio.Event(), asyncio.Event()
    await context.route("**/api/queue/board", lambda route: route.fulfill(json={
        "items": [active], "cursor": 10, "completed_count": 25, "done_day": {"all": 0},
    }))

    async def respond(route):
        args = parse_qs(urlsplit(route.request.url).query)
        calls.append(args)
        if args["q"] == ["устаревший"]:
            stale_started.set()
            await release_stale.wait()
            with suppress(PlaywrightError):  # The browser may already have aborted the request.
                await route.fulfill(json={"items": [task(3)], "next": None, "total": 1})
            return
        if "before" in args:
            await route.fulfill(json={"items": [active, cancelled], "next": None, "total": 3})
        else:
            await route.fulfill(json={"items": [archived], "next": "after-archive", "total": 3})

    await context.route("**/api/queue/search?**", respond)
    try:
        await page.goto(f"{served}/console/#tasks")
        view = browser.view(page, "tasks")
        bar = view.locator(".kbar")
        search = bar.get_by_role("searchbox", name="Поиск задач")
        active_row, archived_row = (view.locator(f"[data-task=T-{i}]") for i in (1, 2))
        await expect(active_row).to_be_visible()
        await expect(bar.locator(":scope > *")).to_have_count(1)
        await search.fill("устаревший")
        await asyncio.wait_for(stale_started.wait(), timeout=8)
        await search.evaluate("""input => {
            for (const value of ["сл", "слово из ТЗ"]) {
                input.value = value;
                input.dispatchEvent(new Event("input", {bubbles: true}));
            }
        }""")
        await expect(archived_row).to_be_visible()
        assert calls == [{"q": ["устаревший"]}, {"q": ["слово из ТЗ"]}]
        release_stale.set()
        await view.get_by_role("button", name="Показать ещё", exact=True).click()
        await expect(active_row).to_be_visible()
        cancelled_row = view.locator("[data-column=done] [data-task=T-4]")
        await expect(cancelled_row).to_be_visible()
        await expect(cancelled_row.locator(".ktime")).to_contain_text("Отменена")
        await expect(view.locator("[data-task=T-4]")).to_have_count(1)
        assert calls[-1] == {"q": ["слово из ТЗ"], "before": ["after-archive"]}
        await expect(view.locator("[data-task=T-3]")).to_have_count(0)
        await search.clear()
        await expect(active_row).to_be_visible()
        await expect(archived_row).to_have_count(0)
        await expect(cancelled_row).to_have_count(0)
        await expect(view.locator(".ksearch-footer")).to_be_hidden()
        assert not problems
    finally:
        release_stale.set()
        await context.close()


async def test_board_search_preserves_loaded_pages_and_retries_the_failed_cursor(chromium, served):
    context, page, problems = await new_page(chromium, served, 1280)
    original, older = task(1), task(2)
    newer, refreshed = task(3), task(2, title="Обновлена на второй странице")
    calls = []

    async def respond(route):
        args = parse_qs(urlsplit(route.request.url).query)
        before = args.get("before", [None])[0]
        calls.append(before)
        if len(calls) in (2, 5):
            await route.fulfill(status=503, json={"detail": "Ошибка страницы поиска"})
            return
        items, after = {
            1: ([original], "original-cursor"),
            3: ([older], None),
            4: ([newer], "updated-cursor"),
            6: ([refreshed], None),
        }[len(calls)]
        await route.fulfill(json={"items": items, "next": after, "total": 2})

    try:
        await context.route("**/api/queue/board", lambda route: route.fulfill(json={
            "items": [original], "cursor": 10, "completed_count": 0, "done_day": {"all": 0},
        }))
        await context.route("**/api/queue/changes?**", lambda route: route.fulfill(json={
            "items": [newer], "removed": [], "cursor": 11, "completed_count": 0, "done_day": {"all": 0},
        }))
        await context.route("**/api/queue/search?**", respond)
        await page.goto(f"{served}/console/#tasks")
        view = browser.view(page, "tasks")
        search = view.get_by_role("searchbox", name="Поиск задач")
        rows = view.locator(".board [data-task]")
        retry = view.get_by_role("button", name="Повторить", exact=True)
        await expect(rows).to_have_count(1)
        await search.fill("слово из ТЗ")
        await view.get_by_role("button", name="Показать ещё", exact=True).click()
        await expect(retry).to_be_visible()
        await expect(rows).to_have_count(1)
        await retry.click()
        await expect(rows).to_have_count(2)
        assert calls == [None, "original-cursor", "original-cursor"]

        await page.evaluate("emit('hello', {cursor: 10, topics: {tasks: '10'}}, 10)")
        await page.evaluate("emit('change', {topic: 'tasks', cursor: '11'}, 11)")
        await expect(retry).to_be_visible()
        await expect(view.locator("[data-task=T-1]")).to_be_visible()
        await expect(view.locator("[data-task=T-2]")).to_be_visible()
        await expect(view.locator("[data-task=T-3]")).to_have_count(0)
        await retry.click()
        await expect(view.get_by_text("Обновлена на второй странице", exact=True)).to_be_visible()
        await expect(view.locator("[data-task=T-3]")).to_be_visible()
        await expect(view.locator("[data-task=T-1]")).to_have_count(0)
        await expect(rows).to_have_count(2)
        await expect(search).to_have_value("слово из ТЗ")
        assert calls == [None, "original-cursor", "original-cursor", None, "updated-cursor", "updated-cursor"]
        assert not problems
    finally:
        await context.close()
