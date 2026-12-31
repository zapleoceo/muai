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
        await expect(table.locator("[data-column=waiting] [data-task=wait-time] .ktime")).to_contain_text("до ")
        await expect(table.locator("[data-column=stuck] [data-task=wait-blocker]")).to_contain_text("Сбой доступа")
        await expect(table.locator("[data-column=stuck] [data-task=wait-elapsed]")).to_contain_text("Окно прошло")
        await expect(table.locator("[data-column=waiting] [data-task=scheduled]")).to_contain_text(
            "Ожидаем согласованное окно")
        missing = table.locator("[data-column=waiting] [data-task=wait-time] .klast[data-kind=missing]")
        await expect(missing).to_contain_text("Ждёт: Причина не указана")
        await expect(table.locator("[data-column=new] [data-task=planned]")).to_be_visible()
        await expect(table.locator("[data-task=scheduled]")).not_to_contain_text("Исполнителя подбирает Диспетчер")
        await expect(table.locator(".janitor")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_open_part_holds_the_card_and_counts_until_the_move_can_finish(served, chromium):
    """Раскрытий на доске больше нет, но правило прежнее: карточку, с которой работают, не переносят из-под рук."""
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        await page.evaluate("""async () => {
          const {kanbanBoard} = await import("./static/js/views/kanban.js");
          const board = kanbanBoard({open: () => {}});
          const item = {room:"main", task_id:"held-move", title:"Карточка с раскрытой причиной",
            state:"waiting", attention_reason:"Ждёт: выкладки\\nПроверка: Сверить версию после выпуска",
            waiting_until:"2099-01-01T12:00:00Z"};
          board.root.id = "held-move-board";
          document.body.append(board.root);
          board.update({waiting:[item]});
          const summary = document.createElement("summary"), part = document.createElement("details");
          summary.textContent = "Раскрытие";
          summary.setAttribute("aria-expanded", "false");
          part.ontoggle = () => summary.setAttribute("aria-expanded", String(part.open));
          part.append(summary, "текст");
          board.root.querySelector("[data-task=held-move]").after(part);
          window.moveHeldCard = () => board.update({work:[{...item, state:"in_progress",
            waiting_until:null, attention_reason:null}]});
        }""")
        board = page.locator("#held-move-board")
        old_column = board.locator("[data-column=waiting]")
        new_column = board.locator("[data-column=work]")
        summary = old_column.get_by_text("Раскрытие", exact=True)
        await summary.press("Enter")
        await expect(summary).to_have_attribute("aria-expanded", "true")
        assert await page.evaluate("window.moveHeldCard()") is True
        await expect(old_column.locator(".count")).to_have_text("1")
        await expect(new_column.locator(".count")).to_have_text("0")
        await expect(board.locator("[data-task=held-move]")).to_have_count(1)

        await summary.press("Enter")
        await expect(summary).to_have_attribute("aria-expanded", "false")
        assert await page.evaluate("window.moveHeldCard()") is False
        await expect(old_column.locator(".count")).to_have_text("0")
        await expect(new_column.locator(".count")).to_have_text("1")
        await expect(new_column.locator("[data-task=held-move]")).to_be_visible()
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_board_number_updates_without_covering_title(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        result = await page.evaluate("""async () => {
          const {kanbanBoard} = await import("./static/js/views/kanban.js");
          const board = kanbanBoard({open: () => { window.opened = true; }});
          document.body.append(board.root);
          const item = {room:"main", task_id:"own", title:"Длинное название ".repeat(8),
            state:"waiting", attention_reason:"Ждёт закрытия карточки №222222"};
          board.update({waiting:[item]});
          const empty = !board.root.querySelector(".knumber");
          board.update({waiting:[{...item,task_number:123456}]});
          const card = board.root.querySelector(".kcard");
          card.style.width = "220px";
          const number = card.querySelector(".knumber");
          Object.defineProperty(navigator, "clipboard", {value: {writeText: async text => { window.copied = text; }}});
          number.click();
          const title = card.querySelector(".title").getBoundingClientRect();
          const box = number.getBoundingClientRect();
          return [empty, number.textContent, title.right <= box.left, box.top < title.bottom,
            box.right <= card.getBoundingClientRect().right, window.copied, Boolean(window.opened)];
        }""")
        assert result == [True, "123456", True, True, True, "123456", False]
        assert not errors
    finally:
        await page.close()
