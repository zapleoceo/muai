"""A scheduled wait is not presented as a dispatch failure."""
from datetime import timedelta

import pytest
import test_console_browser as browser
from dashboard.console.queue_view import board_view
from playwright.async_api import expect
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.janitor import repository as janitor_repo
from vera_shared.office.janitor.rules import RETURN_TO_POOL, Verdict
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
        db.add(RoomTaskRow(room="main", task_id="planned", title="Только план", created_by="codex",
                           status="open", plan_start=due, plan_end=due + timedelta(hours=1)))
        db.add(RoomTaskRow(room="main", task_id="scheduled", title="Есть срок", created_by="codex",
                           status="open", responsible="Server_Dispatcher", waiting_until=due,
                           waiting_reason="Ожидаем согласованное окно"))
        await db.flush()
        for key in ("planned", "scheduled"):
            await janitor_repo.insert_hit(db, "main", key, Verdict(
                RETURN_TO_POOL, "предыдущий держатель пропал", f"pool:1:{key}"), mode="observe", applied=False)
    board = {item.task_id: item for item in (await board_view(now)).items}
    assert board["wait-time"].waiting_until == due and board["wait-time"].state == "waiting"
    assert board["wait-blocker"].waiting_until is None and board["wait-blocker"].state == "blocked"
    assert board["wait-elapsed"].state == "blocked"
    assert board["planned"].waiting_until is None and board["planned"].state == "unassigned"
    assert board["scheduled"].janitor and not board["scheduled"].janitor.applied
    assert board["scheduled"].attention_reason == "Ожидаем согласованное окно"

    page, errors = await browser.open_console(chromium, served, 1280, "#tasks")
    try:
        table = browser.view(page, "tasks").locator(".board")
        await expect(table.locator("[data-column=waiting] [data-task=wait-time]")).to_contain_text("Ждёт до срока")
        await expect(table.locator("[data-column=stuck] [data-task=wait-blocker]")).to_contain_text("Сбой доступа")
        await expect(table.locator("[data-column=stuck] [data-task=wait-elapsed]")).to_contain_text("Окно прошло")
        await expect(table.locator("[data-column=waiting] [data-task=scheduled]")).to_contain_text(
            "Ожидаем согласованное окно")
        missing = table.locator("[data-column=waiting] [data-task=wait-time] .kwait[data-wait=missing]")
        await expect(missing.locator("[data-wait-what]")).to_have_text("Ждёт: Причина не указана")
        await expect(missing.locator(".kwait-review")).to_contain_text("Нужен разбор")
        await expect(table.locator("[data-column=new] [data-task=planned]")).to_be_visible()
        await expect(table.locator("[data-task=scheduled]")).to_contain_text("Исполнителя подбирает Диспетчер")
        await expect(table.locator(".janitor")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()
