"""Project selectors in both console windows, with isolated data."""
import re
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser
from test_console_live_store_browser import new_page, task

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_type_and_project_across_windows(chromium, served, width):
    context, page, problems = await new_page(chromium, served, width)
    catalog = [{"key": "sim", "label": "SIM", "area": "work", "aliases": []},
               {"key": "vera", "label": "Вера", "area": "personal", "aliases": ["muai"]}]
    await context.route("**/api/office-projects", lambda r: r.fulfill(json={"projects": catalog}))
    await context.route("**/api/queue/board", lambda r: r.fulfill(json={
        "items": [task(1, project="SIM"), task(2, project="MuAI")], "cursor": 10,
        "completed_count": 26, "done_day": {"all": 1}, "done_projects": {},
    }))
    requests = []

    async def respond(route):
        url = urlsplit(route.request.url)
        params = parse_qs(url.query)
        requests.append((url.path.split("/")[-1], params))
        if url.path.endswith("/completed"):
            rows = [] if "count_only" in params else [task(3, project="SIM", state="done")]
            await route.fulfill(json={"items": rows, "total": 1, "next": None})
        else:
            await route.fulfill(json={"items": [], "counts": {"open": 0}, "restricted_work": True,
                                      "sources": [], "owners": {}, "projects": ["Vera", "SIM"],
                                      "next": None, "automation": {"enabled": True}, "sla": {}})

    await context.route(re.compile(r"/console/api/(inbox|queue/completed)(?:\?|$)"), respond)
    try:
        for name in ("tasks", "inbox"):
            await page.goto(f"{served}/console/#{name}")
            view = browser.view(page, name)
            if name == "inbox":
                await view.get_by_role("button", name="Фильтры", exact=True).click()
            else:
                await view.locator("[data-task='T-2']").wait_for()
            area = view.get_by_label("Тип", exact=True)
            project = view.get_by_label("Проект", exact=True)
            await area.select_option("work")
            await project.select_option("sim")
            if name == "tasks":
                await view.locator("[data-task='T-1']").wait_for()
                assert not await view.locator("[data-task='T-2']").count()
                lane = view.locator("[data-column=done]")
                await lane.get_by_role("button", name="Загрузить", exact=True).click()
                await lane.locator("[data-task='T-3']").wait_for()
            else:
                await view.get_by_text("Нет входящих по выбранным условиям.", exact=True).wait_for()
                await page.wait_for_timeout(300)
            endpoint = "completed" if name == "tasks" else "inbox"
            assert any(path == endpoint and p.get("area") == ["work"] and p.get("project") == ["sim"]
                       and "count_only" not in p for path, p in requests)
            await area.select_option("personal")
            assert await project.input_value() == ""
            await project.select_option("vera")
            if name == "tasks":
                await view.locator("[data-task='T-2']").wait_for()
                assert not await view.locator("[data-task='T-3']").count()
            assert not problems
    finally:
        await context.close()
