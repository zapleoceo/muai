"""The real Console and Room on temporary SQLite. No live assignments."""
from __future__ import annotations

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.room import handoff, tasks

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_pm_estimate_on_the_card(served, chromium, width):
    key = {"room": "main", "task_id": "pm-hours"}
    await tasks.claim(**key, agent="dot", session="PM_Astra_Acer", lease_seconds=600,
                      title="Подготовить отчёт")
    page, problems = await browser.open_console(chromium, served, width, "#task:main:pm-hours")
    try:
        card = page.locator("[data-card='task:main:pm-hours']")
        await expect(card.locator("[data-key=service]")).to_contain_text("без оценки")
        await card.get_by_label("Действия с задачей").click()
        await card.get_by_text("Передать задачу", exact=True).click()
        await card.get_by_label("Кому").select_option("claude")
        field = card.get_by_label("Оценка работы агента, ч", exact=True)
        await field.fill("0")
        submit = card.get_by_role("button", name="Предложить передачу")
        await submit.click()
        handoff_error = card.locator("[data-key='handoff'] form .error")
        await expect(handoff_error).to_contain_text("положительное")
        await field.fill("1,5")
        await expect(handoff_error).to_be_empty()
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"handoff-{width}")
        await submit.click()
        await expect(card.locator(".timeline")).to_contain_text("Оценка работы агента — 1,5 ч")
        await expect(card.locator("[data-key=service]")).to_contain_text("без оценки")
        await expect(submit).to_have_count(0)
        await handoff.accept(**key, agent="claude", session="example")
        await page.reload()
        await expect(card.locator("[data-key=service]")).to_contain_text("Оценка работы агента")
        await expect(card.locator("[data-key=service]")).to_contain_text("1,5 ч")
        await expect(card.locator(".task-people")).to_contain_text("Claude")
        await browser.shot(page, f"estimate-{width}")
        assert not problems
    finally:
        await page.context.close()
