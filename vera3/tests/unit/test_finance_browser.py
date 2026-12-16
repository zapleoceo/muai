"""Владелец проверяет источники и ведёт личный журнал в рабочем окне."""
from __future__ import annotations

import pytest
import test_console_browser as browser
from dashboard.console import studio_broker
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

chromium = browser.chromium
served = browser.served
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_finance_review_and_accounting(served, chromium, monkeypatch, width):
    async def fake(**kwargs):
        return {"total": {"cost_usd": 0.25, "calls": 8}}

    monkeypatch.setattr(studio_broker, "usage", fake)
    async with get_session() as db:
        db.add(EventRow(source="gmail", source_event_id="receipt", occurred_at=utc_naive_now(),
                        content_text="Списано 10.50 USD за кофе", triage_status="done"))
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    page.set_default_timeout(8000)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_text("На проверку · 1", exact=True).wait_for()
        assert "10,5 USD" in await view.locator(".fin-metric").inner_text()
        assert await view.locator("progress").count() == 1
        await browser.shot(page, f"finance-source-{width}")
        await view.get_by_role("button", name="Источники", exact=True).click()
        await view.get_by_text("Проверить", exact=True).click()
        await view.get_by_label("Название", exact=True).fill("Кофе <b>без HTML</b>")
        await view.get_by_label("Счёт", exact=True).fill("Карта")
        await view.get_by_label("Категория", exact=True).fill("Кафе")
        await view.get_by_text("Подтвердить запись").click()
        await view.get_by_text("Кофе <b>без HTML</b>").wait_for()
        await view.get_by_text("+ Запись").click()
        await view.get_by_label("Название", exact=True).fill("Поступление")
        await view.get_by_label("Тип", exact=True).select_option("income")
        await view.get_by_label("Сумма", exact=True).fill("50,50")
        await view.get_by_label("Счёт", exact=True).fill("Карта")
        await view.get_by_text("Сохранить").click()
        await view.get_by_text("Обзор", exact=True).click()
        await view.get_by_text("AIbroker · Вера", exact=True).wait_for()
        assert "40 USD" in await view.locator(".fin-metric.total").inner_text()
        await browser.shot(page, f"finance-overview-{width}")
        await view.get_by_text("Календарь и долги", exact=True).click()
        await view.get_by_text("Запланировать", exact=True).click()
        await view.get_by_label("Название", exact=True).fill("Вода")
        await view.get_by_label("Сумма", exact=True).fill("15")
        await view.get_by_text("Сохранить").click()
        await view.get_by_text("Вода", exact=True).wait_for()
        await browser.shot(page, f"finance-calendar-{width}")
        assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


async def test_background_pause_and_automatic_followup(served, chromium, monkeypatch):
    async def fake(**kwargs):
        return {"total": {"cost_usd": 0}}

    monkeypatch.setattr(studio_broker, "usage", fake)
    page, errors = await browser.open_console(chromium, served, 375, "#tasks")
    seen = []

    async def batch(route):
        seen.append(route.request.url)
        item = {"id": "evt-1-0", "day": "2026-01-01", "source": "Вера", "kind": "expense",
                "currency": "USD", "amount": "1", "title": "Чек"}
        if len(seen) == 1:
            await page.evaluate("document.querySelector('.fin-page').hidden=true")
        await route.fulfill(json={"items": [item, {**item, "id": f"evt-{10+len(seen)}-0"}],
                                  "next": str(30-len(seen)) if len(seen) < 3 else None, "channels": []})

    try:
        await page.route("**/api/finance/suggestions?**", batch)
        await page.evaluate("location.hash='finance'")
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_text("На проверку · 2 +", exact=True).wait_for(state="attached", timeout=6000)
        assert len(seen) == 1
        await view.evaluate("el => el.hidden=false")
        await view.get_by_text("На проверку · 4", exact=True).wait_for(timeout=6000)
        assert len(set(seen)) == len(seen) == 3
        assert not errors
    finally:
        await page.context.close()
