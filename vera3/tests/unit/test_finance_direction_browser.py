"""Проверка неоднозначных переводов на вымышленных данных."""
from __future__ import annotations

import pytest
import test_console_browser as browser
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

chromium = browser.chromium
served = browser.served


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_direction_must_be_chosen(served, chromium, monkeypatch, width):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    async with get_session() as db:
        db.add(EventRow(source="gmail", project="personal", account="fixture", source_event_id="sample",
                        occurred_at=utc_naive_now(), content_text="Transaction 11 USD", triage_status="done"))
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    page.set_default_timeout(10000)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        await view.get_by_text("На проверку · 1", exact=True).click()
        await view.get_by_text("Проверить", exact=True).click()
        kind = view.get_by_label("Тип", exact=True)
        assert await kind.input_value() == ""
        assert not await kind.evaluate("s => s.checkValidity()")
        await kind.select_option("income")
        assert await kind.input_value() == "income"
        assert await view.get_by_label("Название", exact=True).input_value() == ""
        assert not errors
    finally:
        await page.context.close()
