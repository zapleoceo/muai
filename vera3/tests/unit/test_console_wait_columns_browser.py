"""A scheduled wait is not presented as a dispatch failure."""
from datetime import timedelta

import pytest
import test_console_browser as browser
from dashboard.console.queue_view import board_view
from playwright.async_api import expect
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
async def test_scheduled_wait_has_its_own_column(served, chromium, sqlite_db):
    now = utc_naive_now()
    due = now + timedelta(hours=1)
    async with sqlite_db() as db:
        for key, title, until in (
            ("wait-time", "Ждёт окна", due),
            ("wait-blocker", "Сбой доступа", None),
            ("wait-elapsed", "Окно прошло", now - timedelta(minutes=1)),
        ):
            db.add(RoomTaskRow(room="main", task_id=key, title=title, created_by="codex",
                               status="blocked", waiting_until=until, next_checkpoint_at=due))
    board = {item.task_id: item for item in (await board_view(now)).items}
    assert board["wait-time"].waiting_until == due and board["wait-time"].state == "waiting"
    assert board["wait-blocker"].waiting_until is None and board["wait-blocker"].state == "blocked"
    assert board["wait-elapsed"].state == "blocked"

    page, errors = await browser.open_console(chromium, served, 1280, "#tasks")
    try:
        table = browser.view(page, "tasks").locator(".board")
        await expect(table.locator("[data-column=waiting] [data-task=wait-time]")).to_contain_text("Ждёт до срока")
        await expect(table.locator("[data-column=stuck] [data-task=wait-blocker]")).to_contain_text("Сбой доступа")
        await expect(table.locator("[data-column=stuck] [data-task=wait-elapsed]")).to_contain_text("Окно прошло")
        assert not errors
    finally:
        await page.context.close()
