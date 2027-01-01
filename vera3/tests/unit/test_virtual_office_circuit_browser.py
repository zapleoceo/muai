"""Inspect real journal links without replay, then follow the contacts in demo mode."""
from __future__ import annotations

import pytest
import test_virtual_office_browser as fixture
from playwright.async_api import expect
from test_virtual_office_people_browser import _routes

served = fixture.served
chromium = fixture.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1440])
async def test_journal_contacts_and_demo(served, chromium, width):
    page, errors = await fixture._open(chromium, served, width, {
        "inbox_error": False, "height": 970, "routes": _routes(),
    })
    try:
        office = page.locator("#launcher .vo-office")
        selector = ".vo-scope" if width == 375 else ".vo-bars"
        contacts = office.locator(f"{selector} button")
        await expect(contacts).to_have_count(7)
        await expect(office.locator(".vo-transit")).to_have_count(0)
        await contacts.last.focus()
        await expect(office.locator("[data-probe=source]")).to_have_attribute("data-seat", "dispatch")
        await expect(office.locator("[data-probe=target]")).to_have_count(1)
        await expect(office.locator(".vo-inspect .vo-signal")).to_have_count(1)
        await expect(office.locator(".vo-readout")).to_contain_text("Диспетчер")
        await contacts.last.press("Escape")
        await expect(office.locator("[data-probe], .vo-readout, .vo-transit")).to_have_count(0)
        await contacts.first.click()
        await expect(office.locator(".vo-inspect .vo-signal")).to_have_count(1)
        await office.locator("[data-vo-control=demo]").click()
        await expect(office.locator(".vo-flights .vo-signal")).to_have_count(4)
        stats = await office.evaluate("""el => {
          const pins=Array.from(el.querySelectorAll(".vo-lanes [data-port]"));
          const pin=p=>pins.some(n=>Math.hypot(n.cx.baseVal.value-p.x,n.cy.baseVal.value-p.y)<.1);
          return Array.from(el.querySelectorAll(".vo-flights .vo-signal-line"),p=>[
            p.parentNode.dataset.signal,pin(p.getPointAtLength(0)),pin(p.getPointAtLength(p.getTotalLength()))]);
        }""")
        assert stats == [[kind, True, True] for kind in ("call", "card", "card", "return")]
        await page.emulate_media(reduced_motion="reduce")
        await expect(office.locator(".vo-transit")).to_have_count(0)
        await office.locator("[data-vo-control=demo]").click()
        await expect(office.locator(".vo-transit")).to_have_count(0)
        await expect(office.locator("[data-arrived]")).to_have_count(4)
        assert await fixture.browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
