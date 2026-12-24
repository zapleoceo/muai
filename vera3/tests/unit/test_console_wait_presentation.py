"""Пауза, действующий срок и просрочка в карточке, канбане и Входящих."""
from __future__ import annotations

from datetime import UTC, timedelta, timezone

import pytest
import test_console_browser as browser
from dashboard.console.inbox import feed
from dashboard.console.queue_view import queue_view, task_card
from playwright.async_api import expect
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def seed_waits(db):
    now = utc_naive_now()
    deadlines = {"P-paused": now + timedelta(hours=3), "P-wait": now + timedelta(hours=2),
                 "P-elapsed": now - timedelta(hours=1), "P-unclaimed": now + timedelta(hours=4)}
    for name in deadlines:
        if name != "P-unclaimed":
            await tasks.claim(room="main", task_id=name, agent="codex", lease_seconds=36000,
                              session="browser", title=name)
    async with db() as s:
        for name, until in deadlines.items():
            card = await s.get(RoomTaskRow, ("main", name))
            if card is None:
                card = RoomTaskRow(room="main", task_id=name, title=name, created_by="codex", status="open")
                s.add(card)
            card.waiting_until = until
            card.waiting_reason = "Тестовая причина"
    await pause_by_owner(room="main", task_id="P-paused", reason="Тестовая ручная пауза")
    return deadlines


async def test_wait_presentation_keeps_room_states(sqlite_db):
    dates = await seed_waits(sqlite_db)
    queue = {row.task_id: row for row in (await queue_view("active")).items}
    rows = {m["task"]["task_id"]: m["task"] for m in (await feed.inbox("", "open", "P-", ""))["items"]}
    expected = {"P-paused": "paused", "P-wait": "waiting", "P-elapsed": "stale_progress",
                "P-unclaimed": "unassigned"}
    for name, state in expected.items():
        item, card, inbox = queue[name], await task_card("main", name), rows[name]
        assert item.state == card.item.state == inbox["state"] == state
        assert item.waiting_until == card.item.waiting_until == (dates[name] if state != "paused" else None)
        assert item.wait_elapsed is card.item.wait_elapsed is inbox["wait_elapsed"] is (name == "P-elapsed")
        assert (inbox["waiting_until"] is not None) is (state != "paused")


async def test_wait_status_is_consistent_and_uses_browser_timezone(served, chromium, sqlite_db):
    dates = await seed_waits(sqlite_db)
    zone = timezone(timedelta(hours=7))
    localized = {name: date.replace(tzinfo=UTC).astimezone(zone).strftime("%d.%m, %H:%M")
                 for name, date in dates.items()}
    labels = {"P-paused": "На паузе", "P-wait": "Ждёт до срока · " + localized["P-wait"],
              "P-elapsed": "Срок ожидания вышел · " + localized["P-elapsed"],
              "P-unclaimed": "Ждёт до срока · " + localized["P-unclaimed"]}
    context = await chromium.new_context(viewport={"width": 1280, "height": 800},
                                         timezone_id="Asia/Ho_Chi_Minh", reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                               "url": served}])
    page = await context.new_page()
    page.set_default_timeout(8000)
    try:
        await page.goto(f"{served}/console/#tasks")
        board = browser.view(page, "tasks")
        for name, label in labels.items():
            row = board.locator(f'[data-task="{name}"]')
            await expect(row.locator(".status")).to_have_text(label)
        for name, label in labels.items():
            await page.goto(f"{served}/console/#task:main:{name}")
            detail = page.locator(f'[data-card="task:main:{name}"]')
            word, _, moment = label.partition(" · ")
            await expect(detail.locator(".status")).to_have_text({"Ждёт до срока": "Ждёт"}.get(word, word))
            await expect(detail.locator(".task-state .task-text")).to_have_text("Тестовая причина" if moment else "Тестовая ручная пауза")
            if moment:  # сегодняшний срок показан без даты
                await expect(detail.locator(".task-side")).to_contain_text(moment.split(", ")[1])
        await page.goto(f"{served}/console/#inbox")
        inbox = browser.view(page, "inbox")
        await expect(inbox.get_by_role("button", name="Ждут решения · 0", exact=True)).to_be_visible()
        await expect(inbox.get_by_text("Сообщений без решения нет.", exact=True)).to_be_visible()
        await expect(inbox.locator(".inbox-item")).to_have_count(0)
    finally:
        await context.close()
