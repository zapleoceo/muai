"""Виртуальный офис проверяется с настоящего рабочего стола и синтетическим журналом."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime

import pytest
import test_console_browser as browser
from dashboard.console import session
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def _open(chromium, served, width, fixtures):
    context = await chromium.new_context(viewport={"width": width, "height": 840}, reduced_motion="no-preference")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)

    async def activities(route):
        at = datetime.now(UTC).isoformat()
        fixtures["activity_read"] = True
        prior = {"id": "synthetic-prior", "at": at, "kind": "handoff_accept", "label": "Передача",
                 "room": "main", "task_id": "T-held", "title": "Синтетическая карточка",
                 "source": {"agent": "dispatcher"}, "target": {"agent": "finance"}}
        items = [prior]
        if event := fixtures.get("new_event"):
            items.insert(0, {**prior, **event})
        await route.fulfill(json={"generated_at": at, "broker": [], "items": items})

    async def inbox(route):
        if fixtures["inbox_error"]:
            await route.fulfill(status=503, json={"detail": "Синтетический сбой"})
            if gate := fixtures.get("inbox_failed_response"):
                gate.set()
        else:
            await route.fulfill(json={"generated_at": datetime.now(UTC).isoformat(), "etag": "virtual-office-test",
                                      "items": [], "next": None, "clarifications": [], "counts": {"undecided": 0},
                                      "owners": {}, "sources": [], "projects": [], "sla": {}})

    await context.route("**/console/api/agents/activity", activities)
    await context.route(re.compile(r"/console/api/inbox(?:\?|$)"), inbox)
    page = await context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(f"{served}/console/", wait_until="domcontentloaded")
    return page, errors


@pytest.mark.parametrize("width", [320, 1280])
async def test_virtual_office_desktop_navigation_and_empty_queue(served, chromium, width):
    page, errors = await _open(chromium, served, width, {"inbox_error": False})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office).to_be_visible()
        queue = office.locator("[data-vo-metric=inbox]")
        await expect(queue).to_have_attribute("data-state", "fresh")
        await expect(queue.locator("strong")).to_have_text("0")
        await expect(office.locator(".vo-route[data-active=true]")).to_have_count(0)
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"virtual-office-{width}")

        dispatcher = office.locator("[data-vo-zone=dispatch]")
        await dispatcher.click()
        await expect(office.locator(".vo-passport")).to_be_visible()
        await page.keyboard.press("Escape")
        await expect(office.locator(".vo-passport")).not_to_be_visible()
        await expect(dispatcher).to_be_focused()
        collapse = office.locator("[data-vo-control=collapse]")
        await collapse.click()
        await expect(office.locator("#vo-content")).not_to_be_visible()
        await collapse.click()
        await expect(office.locator("#vo-content")).to_be_visible()

        await office.locator("[data-vo-open=inbox]").click()
        await page.wait_for_url("**/#inbox")
        await expect(browser.view(page, "inbox")).to_be_visible()
        await page.get_by_role("button", name="Рабочий стол", exact=True).click()
        await expect(office).to_be_visible()
        await office.locator("[data-vo-open=tasks]").click()
        await page.wait_for_url("**/#tasks")
        await expect(browser.view(page, "tasks")).to_be_visible()
        assert not errors
    finally:
        await page.context.close()


async def test_virtual_office_distinguishes_missing_data_from_stale_zero(served, chromium):
    fixtures = {"inbox_error": True, "inbox_failed_response": asyncio.Event()}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        queue = office.locator("[data-vo-metric=inbox]")
        refresh = office.locator("[data-vo-control=refresh]")
        await asyncio.wait_for(fixtures["inbox_failed_response"].wait(), timeout=10)
        await expect(queue).to_have_attribute("data-state", "unknown")
        await expect(queue.locator("strong")).not_to_have_text("0")

        fixtures["inbox_error"] = False
        await refresh.click()
        await expect(queue).to_have_attribute("data-state", "fresh")
        await expect(queue.locator("strong")).to_have_text("0")

        fixtures["inbox_error"] = True
        await refresh.click()
        await expect(queue).to_have_attribute("data-state", "stale")
        await expect(queue.locator("strong")).to_have_text("0")
        assert not errors
    finally:
        await page.context.close()


async def test_virtual_office_only_animates_new_confirmed_scoped_transfer(served, chromium):
    fixtures = {"inbox_error": False}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        queue = office.locator("[data-vo-metric=inbox]")
        refresh = office.locator("[data-vo-control=refresh]")
        routes = office.locator(".vo-route[data-active=true][data-mode=confirmed]")
        await expect(queue).to_have_attribute("data-state", "fresh")
        await expect(office.locator(".vo-feed li")).to_have_count(1)
        await expect(routes).to_have_count(0)
        assert fixtures.get("activity_read")

        # A different room may contain the same task ID: it cannot light up our map.
        fixtures["new_event"] = {"id": "synthetic-wrong-room", "room": "another-fixture-room"}
        async with page.expect_response(re.compile(r"/console/api/agents/activity$")):
            await refresh.click()
        await expect(refresh).to_be_enabled()
        await expect(routes).to_have_count(0)

        fixtures["new_event"] = {"id": "synthetic-new"}
        await refresh.click()
        await expect(routes).to_have_count(1)
        await expect(office.locator(".vo-route-info")).to_contain_text("Диспетчер → Финансист")
        await page.evaluate("""async () => (await import("/console/static/js/area.js")).saveArea("work")""")
        await expect(office.locator(".vo-route-info")).not_to_contain_text("Диспетчер → Финансист")
        await expect(routes).to_have_count(0)
        await expect(office.locator(".vo-feed li")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()
