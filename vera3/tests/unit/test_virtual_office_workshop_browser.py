"""Реальный виджет с контролируемыми данными о работе Редактора."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
import test_virtual_office_browser as office
from playwright.async_api import expect

served = office.served
chromium = office.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 768, 1440])
async def test_workshop_reports_life_and_loss_of_data(served, chromium, width):
    runtime = {
        "available": True,
        "complete": True,
        "roles": [
            {"id": "secretary", "name": "Секретарь"},
            {"id": "editor", "name": "Редактор"},
            {"id": "analyst", "name": "Аналитик"},
        ],
        "jobs": [{"id": "sample", "status": "running", "role": "secretary", "editor": True,
                  "action": "Готовит письмо", "started_at": datetime.now(UTC).isoformat()}],
    }

    async def activity(route):
        await route.fulfill(json={
            "generated_at": datetime.now(UTC).isoformat(), "items": [], "handoffs": [],
            "transfers": [], "broker": [], "runtime": runtime,
        })

    page, errors = await office._open(chromium, served, width, {
        "scope_board": True, "inbox_error": False, "routes": {"**/console/api/agents/activity": activity},
    })
    try:
        widget = page.locator("#launcher .vo-office")
        editor = widget.locator('[data-seat="role:editor"]')
        await expect(editor).to_have_count(1)
        await expect(editor.locator("summary")).to_contain_text("Готовит письмо")
        await expect(editor.locator(".vo-bench")).to_have_attribute("data-mode", "work")
        await expect(widget.locator('[data-seat="role:analyst"] summary')).to_contain_text("Спит")
        await expect(widget.locator("[data-depot]")).to_have_count(3)
        assert await office.browser.no_sideways_scroll(page)
        await expect(editor.locator(".vo-rig")).to_be_hidden()
        await expect(editor.locator("summary .portrait")).to_be_visible()
        assert await editor.evaluate("e => e.offsetWidth === 216")
        await expect(widget.locator('[data-seat="role:analyst"]')).to_have_attribute("data-compact", "")
        await editor.locator("summary").click()
        await expect(editor.locator(".vo-job-info")).to_contain_text("В работе · 1")
        await page.emulate_media(reduced_motion="reduce")
        assert not await widget.locator(".vo-rig").evaluate_all("all=>all.some(e=>e.getAnimations().length)")
        runtime.update(available=False, complete=False, jobs=[])
        await widget.locator("[data-vo-control=refresh]").click()
        await expect(editor.locator("summary")).to_contain_text("Нет данных")
        await expect(editor.locator(".vo-job-info")).to_be_visible()
        await widget.locator("[data-vo-control=collapse]").click()
        await expect(widget.locator("[data-vo-control=events]")).to_be_hidden()
        assert not errors
    finally:
        await page.context.close()
