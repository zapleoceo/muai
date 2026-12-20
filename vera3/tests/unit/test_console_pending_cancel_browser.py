"""R3 в настоящем браузере: строка «Неприменённые отмены: N» на рабочем столе, панель и «Применить»."""
from __future__ import annotations

import pytest
import test_console_browser as browser
from test_console_browser import open_console, view
from test_console_pending_cancel import seed_open, seed_scope

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def test_desk_line_lists_pending_cancellations_and_apply_clears_them(
        served, chromium, sqlite_db):
    await seed_open("T-a", "T-b")
    await seed_scope(["T-a", "T-b"])
    page, problems = await open_console(chromium, served, 1280)
    panel = view(page, "summary").locator("details.pending-cancel")
    await panel.locator("summary").get_by_text("Неприменённые отмены: 2", exact=True).wait_for()
    await panel.locator("summary").click()
    items = panel.locator("ul.pending-list li")
    assert await items.count() == 2
    shown = await panel.inner_text()
    assert "Задача T-a" in shown and "room:12" in shown
    page.once("dialog", lambda dialog: dialog.accept())
    await panel.locator("[data-act=apply-cancellations]").click()
    await panel.locator("summary").get_by_text("Неприменённые отмены: 0", exact=True).wait_for()
    assert await panel.locator("[data-act=apply-cancellations]").count() == 0
    queue = await page.evaluate("fetch('/console/api/queue?tab=done').then(r => r.json())")
    assert sorted(i["task_id"] for i in queue["items"]) == ["T-a", "T-b"]
    assert problems == []


async def test_declining_the_confirm_keeps_the_tasks(served, chromium, sqlite_db):
    await seed_open("T-a")
    await seed_scope(["T-a"])
    page, problems = await open_console(chromium, served, 1280)
    panel = view(page, "summary").locator("details.pending-cancel")
    await panel.locator("summary").get_by_text("Неприменённые отмены: 1", exact=True).wait_for()
    await panel.locator("summary").click()
    page.once("dialog", lambda dialog: dialog.dismiss())
    await panel.locator("[data-act=apply-cancellations]").click()
    await page.wait_for_timeout(300)
    assert await panel.locator("ul.pending-list li").count() == 1
    queue = await page.evaluate("fetch('/console/api/queue?tab=done').then(r => r.json())")
    assert queue["items"] == []
    assert problems == []


async def test_no_line_when_the_endpoint_is_down(served, chromium, sqlite_db):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800})
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE,
                                "value": browser.console_token(), "url": served}])
    await context.route("**/api/pending-cancellations", lambda route: route.fulfill(status=500, body="boom"))
    page = await context.new_page()
    await page.goto(f"{served}/console/#summary")
    await view(page, "summary").locator(".desk-kanban").wait_for()
    assert await page.locator("details.pending-cancel").count() == 0
    await context.close()
