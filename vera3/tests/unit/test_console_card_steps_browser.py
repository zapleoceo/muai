"""Шаги карточки в Chromium: счёт на доске и список в открытой карточке (docs/console-board-cards.md)."""
from __future__ import annotations

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.room import tasks

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
STEPS = ["Колонка и миграция", {"text": "Инструменты", "done": True, "ref": "https://github.com/zapleoceo/muai/pull/7"},
         {"text": "Пульт", "ref": "после выпуска"}]


@pytest.mark.parametrize("width", [375, 1280])
async def test_board_counts_steps_and_the_open_card_lists_them(served, chromium, width):
    await tasks.update(room="main", task_id="T-held", agent="claude", fencing_token=1, steps=STEPS)
    page, errors = await browser.open_console(chromium, served, width, "#tasks")
    try:
        board = browser.view(page, "tasks").locator(".board")
        await expect(board.locator("[data-task='T-held'] .ktime")).to_contain_text("шаги 1/3")
        await expect(board.locator("[data-task='T-free'] .ktime")).not_to_contain_text("шаги")
        await board.locator("[data-task='T-held']").click()
        plan = page.locator("[data-card='task:main:T-held'] .task-plan")
        await expect(plan.locator("h2")).to_have_text("Шаги · 1/3")
        rows = plan.locator("li")
        await expect(rows).to_have_count(3)
        assert await rows.evaluate_all("rows => rows.map(row => row.hasAttribute('data-done'))") == [False, True, False]
        await expect(rows.nth(1).get_by_role("link", name="PR #7")).to_have_attribute("href", STEPS[1]["ref"])
        await expect(rows.nth(2)).to_contain_text("после выпуска")
        assert await rows.nth(2).get_by_role("link").count() == 0
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"card-steps-{width}")
        assert not errors
    finally:
        await page.context.close()
