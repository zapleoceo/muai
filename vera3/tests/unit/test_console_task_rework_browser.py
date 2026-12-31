"""Карточка задачи: ТЗ сверху, действия под «•••», возврат на доработку, комментарии и связи с экрана."""
# ruff: noqa: F811
from __future__ import annotations

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from sqlalchemy import select
from test_console_browser import chromium, open_console, served  # noqa: F401
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room import tasks
from vera_shared.room.task_open import open_task

pytestmark = pytest.mark.asyncio
BRIEF = ("Цель: Сделать виджет сервера компактной схемой.\nСейчас: Плитка занимает половину экрана.\n"
         "Нужно: Заменить плитку схемой, подписи убрать.\n"
         "Критерии: Схема видна без прокрутки. На телефоне 390 пикселей ничего не съезжает. Обновляется раз в минуту.\n"
         "Проверка в проде: открыть Рабочий стол.")
MENU = "Действия с задачей"


async def _themes(page, name: str) -> None:
    for theme in ("dark", "light"):
        await page.evaluate("dark => document.body.classList.toggle('dark', dark)", theme == "dark")
        await browser.shot(page, f"{name}-{theme}")


async def _number(task_id: str) -> int:
    async with get_session() as db:
        return await db.scalar(select(RoomTaskEventRow.id).where(RoomTaskEventRow.task_id == task_id)
                               .order_by(RoomTaskEventRow.id).limit(1))


@pytest.mark.parametrize("width", [375, 1280])
async def test_finished_card_goes_back_to_work_and_gets_a_link(served, chromium, width):
    for task_id, title, step in (("R-1", "Компактный виджет нагрузки сервера", BRIEF), ("R-2", "Схема офиса", "Нарисовать")):
        await open_task(room="main", task_id=task_id, agent="dot", title=title, paths=None, project="muai",
                        next_action=step, responsible="claude", auto_pickup=True)
    held = await tasks.claim(room="main", task_id="R-1", agent="claude", lease_seconds=900)
    await tasks.release(room="main", task_id="R-1", agent="claude", fencing_token=held["fencing_token"], status="done",
                        note="готово", owner_result="Виджет заменён схемой.")
    page, problems = await open_console(chromium, served, width, "#task:main:R-1")
    try:
        card = page.locator("[data-card='task:main:R-1']")
        order = card.locator("[data-key=order]")
        await expect(order).to_contain_text("Заменить плитку схемой")
        await expect(order.locator(".task-ready li")).to_have_count(3)
        assert (await order.bounding_box())["y"] < (await card.locator("[data-key=details]").bounding_box())["y"]
        head = await page.locator("dialog > header").last.bounding_box()
        assert (await card.get_by_label(MENU).bounding_box())["y"] >= head["y"] + head["height"]  # не закрывает «Закрыть»
        await card.get_by_label(MENU).click()
        await _themes(page, f"card-menu-{width}")
        assert await browser.no_sideways_scroll(page)
        await card.get_by_text("Вернуть на доработку", exact=True).first.click()
        await card.get_by_label("Комментарий", exact=True).fill("Плитка осталась широкой")
        await card.get_by_role("button", name="Вернуть на доработку").click()
        await expect(card.locator(".task-comments")).to_contain_text("вернул на доработку")
        await expect(card.locator(".comment-text")).to_have_text("Плитка осталась широкой")
        await expect(card.locator("[data-action=pause]")).to_have_count(1)  # снова в работе
        await expect(order).to_contain_text("Заменить плитку схемой")

        await card.get_by_text("Связать с задачей", exact=True).click()
        await card.get_by_label("Вид связи").select_option("related")
        await card.get_by_label("Номер задачи").fill("999999999")
        await card.get_by_role("button", name="Связать", exact=True).click()
        await expect(card.get_by_role("alert").filter(has_text="Задачи с таким номером нет")).to_be_visible()
        await card.get_by_label("Номер задачи").fill(f"№{await _number('R-2')}")
        await card.get_by_role("button", name="Связать", exact=True).click()
        linked = card.locator(".task-linked li")
        await expect(linked).to_contain_text("связана")
        await page.keyboard.press("Escape")
        await expect(card.locator(".task-menu")).not_to_have_attribute("open", "")
        await _themes(page, f"card-rework-{width}")
        assert await browser.no_sideways_scroll(page)
        await linked.get_by_role("button").click()
        await expect(linked).to_have_count(0)
        assert [p for p in problems if "404" not in p] == []
    finally:
        await page.context.close()
