"""Карточка задачи: после ошибки передачи форма снова доступна и набранное не потеряно. Данные вымышленные."""
from __future__ import annotations

import json

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.room import tasks

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_form_is_usable_again_after_a_failed_handoff(served, chromium, width):
    """Сломать: в catch формы передачи (task-handoff.js) убрать
    `target.disabled = estimate.disabled = submit.disabled = false;`."""
    key = {"room": "main", "task_id": "pm-failed"}
    await tasks.claim(**key, agent="dot", session="PM_Astra_Acer", lease_seconds=600,
                      title="Подготовить отчёт")
    page, problems = await browser.open_console(chromium, served, width, "#task:main:pm-failed")
    sent: list[dict] = []

    async def refuse(route) -> None:
        sent.append(route.request.post_data_json)
        await route.fulfill(status=500, content_type="application/json",
                            body=json.dumps({"detail": "синтетический сбой"}))

    try:
        card = page.locator("[data-card='task:main:pm-failed']")
        await card.get_by_label("Действия с задачей").click()
        await card.get_by_text("Передать задачу", exact=True).click()
        target = card.get_by_label("Кому")
        await target.select_option("claude")
        estimate = card.get_by_label("Оценка работы агента, ч", exact=True)
        await estimate.fill("1,5")
        submit = card.get_by_role("button", name="Предложить передачу")
        await page.route("**/handoff", refuse)
        async with page.expect_request("**/handoff"):
            await submit.click()
        await expect(card.locator("[data-key='handoff'] form .error")).not_to_be_empty()
        await expect(target).to_be_enabled()
        await expect(estimate).to_be_enabled()
        await expect(submit).to_be_enabled()
        await expect(target).to_have_value("claude")
        await expect(estimate).to_have_value("1,5")
        await page.unroute("**/handoff", refuse)
        await submit.click()  # без повторного ввода: форма принимает отправку
        await expect(card.locator(".timeline")).to_contain_text("Оценка работы агента — 1,5 ч")
        assert len(sent) == 1 and sent[0]["to"] == "claude"
        assert not [p for p in problems if "500" not in str(p)]
    finally:
        await page.context.close()
