"""Экран «Входящие» открывается на сообщениях без решения, исполнители видны на доске."""
from datetime import timedelta

import pytest
import test_console_browser as browser
from dashboard.console.inbox import marks
from playwright.async_api import expect
from test_inbox_dispatch import add
from test_inbox_undecided import card, message
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.inbox import alarm
from vera_shared.owner_mail import box
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_undecided_message_and_linked_card(served, chromium, sqlite_db, width):
    await add(sqlite_db, *message(1), *message(2, task="vera-inbox-2"), card("vera-inbox-2", "2"))
    page, errors = await browser.open_console(chromium, served, width, "#inbox")
    try:
        view = browser.view(page, "inbox")
        await expect(view.get_by_role("button", name="Ждут решения · 1", exact=True)).to_have_attribute(
            "aria-pressed", "true")
        await expect(view.locator(".inbox-item")).to_have_count(1)
        await expect(view.locator('[data-id="1"] .inbox-reaction')).to_contain_text("Ждёт вас · Нужны вы")
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
        await browser.shot(page, f"{width}-inbox-undecided")

        await view.get_by_role("button", name="История", exact=True).click()
        await expect(view.locator(".inbox-item")).to_have_count(2)
        linked = view.locator('[data-id="2"]')
        await linked.locator("summary").first.click()
        await linked.get_by_role("button", name="Открыть карточку").click()
        await page.locator('[data-card="task:main:vera-inbox-2"]').wait_for()
        await page.get_by_role("button", name="Назад", exact=True).click()

        await view.get_by_role("button", name="Открыть доску задач", exact=True).click()
        board = browser.view(page, "tasks")
        await expect(board.locator('[data-task="vera-inbox-2"]')).to_be_visible()
        await expect(board.locator('[data-task="T-free"]')).to_be_visible()
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_waiting_number_is_one_and_says_when_it_is_total(served, chromium, sqlite_db, monkeypatch, width):
    monkeypatch.setattr(marks, "UNDECIDED_LIMIT", 2)
    await add(sqlite_db, *message(1), *message(2), *message(3))
    page, errors = await browser.open_console(chromium, served, width, "#inbox")
    try:
        view = browser.view(page, "inbox")
        await expect(view.get_by_role("button", name="Ждут решения · 2+", exact=True)).to_be_visible()
        await expect(view.locator(".inbox-item")).to_have_count(2)
        await view.locator(".inbox-sla summary").click()
        note = view.locator(".inbox-sla-note")
        await expect(note).to_contain_text("Ждут решения: 2+")
        await expect(note).not_to_contain_text("ждут вас")

        await view.get_by_role("searchbox").fill("№3")
        await expect(view.get_by_role("button", name="Ждут решения · всего 2+", exact=True)).to_be_visible()
        await expect(note).to_contain_text("Ждут решения: всего 2+")
        await expect(view.locator(".inbox-item")).to_have_count(1)
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
        await browser.shot(page, f"{width}-inbox-total")

        await view.get_by_role("button", name="Сбросить", exact=True).click()
        await expect(view.get_by_role("button", name="Ждут решения · 2+", exact=True)).to_be_visible()
        await view.get_by_role("button", name="Фильтры", exact=True).click()
        await view.get_by_label("Источник входящих").select_option("gmail")
        await expect(view.get_by_role("button", name="Ждут решения · всего 2+", exact=True)).to_be_visible()
        await expect(view.locator(".inbox-item")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()


async def test_alarm_that_did_not_reach_telegram_is_on_top(served, chromium, sqlite_db):
    old = utc_naive_now() - timedelta(days=2)
    async with get_session() as db:
        await alarm.raise_alarm(db, 1, channel="Почта")
        await alarm.raise_alarm(db, 2, channel="Банк")
    for _ in range(2):
        assert await alarm.mail_alarm(old, lambda found: (found.title, found.title))
    async with get_session() as db:
        unclear = await db.get(ConsoleStudioItemRow, (box.KIND, "alarm:2"))
        unclear.body = {**unclear.body, "state": "unknown"}
    page, errors = await browser.open_console(chromium, served, 375, "#inbox")
    try:
        line = browser.view(page, "inbox").locator(".inbox-alarms")
        await expect(line).to_contain_text("Тревога безопасности не дошла в Telegram: Почта")
        await expect(line).to_contain_text("Тревога безопасности, возможно, не дошла в Telegram: Банк")
        await expect(line.get_by_role("link", name="Открыть").first).to_have_attribute("href", "#event:1")
        assert await browser.no_sideways_scroll(page) and not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_board_filters_open_cards_by_executor(served, chromium, width):
    base = {"room": "main", "area": "personal", "state": "in_progress", "state_label": "В работе",
            "age_s": 30, "project": "Demo"}
    items = [
        {**base, "task_id": "A", "title": "Своя сессия", "responsible": "dot",
         "holder": {"agent": "codex", "session": "Acer"}},
        {**base, "task_id": "B", "title": "Назначена", "responsible": "dot", "holder": None},
        {**base, "task_id": "C", "title": "Доставляется", "responsible": "dot",
         "holder": {"agent": "vera", "session": None}},
    ]
    page, errors = await browser.open_console(chromium, served, width)
    try:
        await page.route("**/api/queue/board", lambda route: route.fulfill(
            json={"items": items, "done_day": {"all": 0}, "completed_count": 0}))
        await page.goto(f"{served}/console/#tasks")
        # Стол уже прочитал очередь: перечитываем раздел с подменённым ответом.
        await page.get_by_role("button", name="Обновить раздел").click()
        board = browser.view(page, "tasks")
        await expect(board.locator(".kcard")).to_have_count(3)
        executor = board.get_by_label("Исполнитель", exact=True)
        await expect(executor.locator("option")).to_have_text(["Все исполнители · 3", "Дот · 2", "Codex · 1"])
        await executor.select_option("Codex")
        await expect(board.locator(".kcard")).to_have_count(1)
        await expect(board.locator('[data-task="A"]')).to_be_visible()
        assert await browser.no_sideways_scroll(page)
        await board.get_by_role("button", name="Сбросить", exact=True).click()
        await expect(board.locator(".kcard")).to_have_count(3)
        assert not errors
    finally:
        await page.context.close()
