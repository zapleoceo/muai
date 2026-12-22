"""Filtering the kanban must never look like a lost queue."""
import pytest
import test_console_browser as browser

chromium = browser.chromium
served = browser.served
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width,area,project,total", [
    (375, "work", "", 29),
    (1280, "all", "old-project", 37),
    (375, "personal", "old-project", 37),
    (1280, "all", "", 0),
])
async def test_filter_recovery(served, chromium, width, area, project, total):
    page, errors = await browser.open_console(chromium, served, width)
    states = (["in_progress"] * 11 + ["blocked"] * 25 + ["waiting"] if total == 37
              else ["in_progress"] * 2 + ["blocked"] * 27)[:total]
    items = [{"room": "main", "task_id": f"T-{i}", "title": f"Проверка {i}",
              "area": "work" if total == 37 and i == 0 else "personal",
              "state": state, "state_label": state, "age_s": 30, "project": "Demo"}
             for i, state in enumerate(states)]

    async def queue(route):
        await route.fulfill(json={"items": items, "done_day": {"all": 0}, "completed_count": 0})

    try:
        await page.route("**/api/queue/board", queue)
        await page.route("**/api/office-projects", lambda route: route.fulfill(json={
            "projects": [{"key": "old-project", "label": "Старый проект", "area": "personal"}],
        }))
        await page.goto(f"{served}/console/#tasks")
        root = browser.view(page, "tasks")
        if area != "all":
            await root.get_by_role("combobox", name="Тип").select_option(area)
        if project:
            await root.get_by_role("combobox", name="Проект").select_option(project)
        hint = root.locator(".kfilter-hint")
        await hint.wait_for()
        reset = hint.get_by_role("button", name="Сбросить фильтры")
        if not total:
            assert await hint.inner_text() == "Открытых задач нет"
            assert not await reset.count()
            return
        assert str(total) in await hint.inner_text()
        assert not await root.locator(".kcard").count()
        await reset.click()
        await root.locator(".kcard").first.wait_for()
        assert not await hint.is_visible()
        assert await root.locator(".kcard").count() == total
        assert await root.locator("[data-column=work] .kcard").count() == (12 if total == 37 else 2)
        assert not await root.get_by_role("combobox", name="Тип").input_value()
        assert not await root.get_by_role("combobox", name="Проект").input_value()
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
