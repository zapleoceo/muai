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
            await route.fulfill(json={"items": [active], "next": None, "total": 2})
        else:
            await route.fulfill(json={"items": [archived], "next": "after-archive", "total": 2})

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
        assert calls[-1] == {"q": ["слово из ТЗ"], "before": ["after-archive"]}
        await expect(view.locator("[data-task=T-3]")).to_have_count(0)
        await search.clear()
        await expect(active_row).to_be_visible()
        await expect(archived_row).to_have_count(0)
        await expect(view.locator(".ksearch-footer")).to_be_hidden()
        assert not problems
    finally:
        release_stale.set()
        await context.close()
