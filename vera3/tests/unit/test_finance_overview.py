"""The overview always separates proposed operations from posted amounts."""
from __future__ import annotations

from uuid import uuid4

import pytest
import test_console_browser as browser
from dashboard.console import studio_broker
from dashboard.console.finance import ledger
from dashboard.console.studio_team import state as st
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

chromium = browser.chromium
served = browser.served
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
@pytest.mark.parametrize("posted", [False, True])
async def test_proposals_visible_without_affecting_the_ledger(served, chromium, monkeypatch, width, posted):
    async def fake(**kwargs):
        return {"total": {"cost_usd": 0}}

    monkeypatch.setattr(studio_broker, "usage", fake)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    if posted:
        entry = ledger.Record(rev=0, kind="income", currency="USD", amount="8", title="Разовая работа", day=ledger.today())
        await st.edit(ledger.STORE, str(uuid4()), 0, {**entry.clean(), "source": "Вручную"})
    async with get_session() as db:
        for n, text in enumerate(["Refund 4 EUR", "Transaction 11 USD", "Debit amount: 13 USD", "Credit amount: 12 USD"]):
            db.add(EventRow(source="gmail", account="fixture", source_event_id=str(n), project="personal",
                            occurred_at=utc_naive_now(), triage_status="done", content_text=text))
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    view = browser.window(page, "finance").locator(".fin-page")
    await view.get_by_role("button", name="Ручной журнал и исключения").click()
    try:
        panel = view.locator(".fin-proposals")
        await panel.get_by_text("На проверку · 4", exact=True).wait_for()
        assert await panel.locator(".fin-proposal").count() == 4
        assert not await view.evaluate("e => Array.from(e.childNodes).some(n => n.nodeType === 3 && n.textContent.trim())")
        await panel.get_by_text("+ 12 USD", exact=True).wait_for()
        await panel.get_by_text("− 13 USD", exact=True).wait_for()
        await panel.get_by_text("4 EUR", exact=True).wait_for()
        neutral = panel.locator('[data-direction="neutral"]')
        assert "Уточнить направление" in await neutral.inner_text()
        assert await neutral.locator(".fin-value").inner_text() == "11 USD"
        chart = await view.locator(".fin-centres").bounding_box()
        first = await panel.locator(".fin-proposal").first.bounding_box()
        assert chart and first and first["y"] >= chart["y"] + chart["height"]
        await panel.locator(".fin-proposal").first.scroll_into_view_if_needed()
        if posted:
            assert "8 USD" in await view.locator(".fin-metric.plus").inner_text()
            assert "0 USD" in await view.locator(".fin-metric.minus").inner_text()
        else:
            assert not await view.locator(".fin-metrics").count()
            assert await view.locator(".fin-estimate").count() == 2
        assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        await browser.shot(page, f"finance-proposals-{width}-{posted}")
        await neutral.click()
        assert await view.get_by_label("Тип", exact=True).input_value() == ""
        await view.get_by_text("Отмена", exact=True).click()
        await view.locator('[data-direction="expense"]').click()
        assert await view.get_by_label("Тип", exact=True).input_value() == "expense"
        await view.get_by_text("Отмена", exact=True).click()
        await view.get_by_role("button", name="На проверку · 4", exact=True).click()
        assert await view.locator(".fin-draft").count() == 4
        assert not await view.evaluate("e => Array.from(e.childNodes).some(n => n.nodeType === 3 && n.textContent.trim())")
        assert len(await st.rows(ledger.STORE)) == int(posted)
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
