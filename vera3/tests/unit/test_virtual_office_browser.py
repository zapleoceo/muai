"""Виртуальный офис проверяется с настоящего рабочего стола и синтетическим журналом."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser
from dashboard.console import session
from playwright.async_api import Error, expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def _open(chromium, served, width, fixtures):
    context = await chromium.new_context(viewport={"width": width, "height": 840}, reduced_motion="no-preference")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    if fixtures.get("initial_work"):
        await context.add_init_script("""localStorage.setItem("console.kanban",
                                                                JSON.stringify({area: "work"}));""")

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
        params = parse_qs(urlsplit(route.request.url).query)
        if params.get("area") == ["work"] and params.get("decision") == ["undecided"]:
            fixtures.setdefault("work_inbox", asyncio.Event()).set()
        if fixtures["inbox_error"]:
            await route.fulfill(status=503, json={"detail": "Синтетический сбой"})
            if gate := fixtures.get("inbox_failed_response"):
                gate.set()
        else:
            await route.fulfill(json={"generated_at": datetime.now(UTC).isoformat(), "etag": "virtual-office-test",
                                      "items": [], "next": None, "clarifications": [], "counts": {"undecided": 0},
                                      "owners": {}, "sources": [], "projects": [], "sla": {}})

    async def agents(route):
        at = datetime.now(UTC).isoformat()
        if started := fixtures.get("agents_started"):
            started.set()
        try:
            if release := fixtures.get("agents_release"):
                await release.wait()
            await route.fulfill(json={
                "generated_at": at, "accounts": [], "managed": [],
                "dispatcher": {"available": True, "alive": True, "pulse_at": at,
                               "host": "SYNTHETIC_PRIVATE_HOST", "model_served": "SYNTHETIC_PRIVATE_MODEL"},
            })
        except Error:
            # The client is also allowed to cancel an obsolete private request.
            if "agents_release" not in fixtures:
                raise
        finally:
            if finished := fixtures.get("agents_finished"):
                finished.set()

    await context.route("**/console/api/agents/activity", activities)
    if "agents_started" in fixtures:
        await context.route("**/console/api/agents", agents)
    await context.route(re.compile(r"/console/api/inbox(?:\?|$)"), inbox)
    page = await context.new_page()
    errors = []
    if "record_requests" in fixtures:
        page.on("request", lambda request: fixtures["record_requests"].append(urlsplit(request.url).path))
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



async def test_virtual_office_work_only_reads_scoped_data_and_shows_departments(served, chromium):
    fixtures = {"inbox_error": False, "initial_work": True, "record_requests": []}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        queue = office.locator("[data-vo-metric=inbox]")
        await expect(office.locator(".vo-scope")).to_contain_text("Работа")
        await expect(queue).to_have_attribute("data-state", "fresh")
        await expect(queue.locator("strong")).to_have_text("0")
        assert fixtures["work_inbox"].is_set()
        await expect(office.locator("[data-vo-room=dot]")).not_to_be_visible()
        for department in ("dispatch", "pm", "finance", "otk", "dev", "vera"):
            await expect(office.locator(f"[data-vo-department={department}]")).to_be_visible()
        await expect(office.locator("[data-vo-department=finance]")).to_have_attribute("data-state", "unknown")
        await expect(office.locator("[data-vo-open=inbox]")).to_be_disabled()
        await expect(office.locator("[data-vo-open=queue]")).to_be_disabled()

        refresh = office.locator("[data-vo-control=refresh]")
        async with page.expect_response(re.compile(r"/console/api/inbox\?.*area=work")):
            await refresh.click()
        forbidden = {"/console/api/agents", "/console/api/agents/activity", "/console/api/finance/financier"}
        assert forbidden.isdisjoint(fixtures["record_requests"])
        await office.locator("[data-vo-dept-open=dev]").click()
        await page.wait_for_url("**/#tasks")
        task_view = browser.view(page, "tasks")
        await expect(task_view.get_by_label("Тип")).to_have_value("work")
        # The same existing Tasks window must be re-aimed, not retain another area's rows.
        await task_view.get_by_label("Тип").select_option("personal")
        await page.get_by_role("button", name="Рабочий стол", exact=True).click()
        await office.locator("[data-vo-dept-open=pm]").click()
        await expect(task_view.get_by_label("Тип")).to_have_value("work")
        assert not errors
    finally:
        await page.context.close()


async def test_virtual_office_discards_late_personal_response_after_work_switch(served, chromium):
    started, release, finished, work_inbox = (asyncio.Event() for _ in range(4))
    fixtures = {"inbox_error": False, "agents_started": started, "agents_release": release,
                "agents_finished": finished, "work_inbox": work_inbox}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        await asyncio.wait_for(started.wait(), timeout=10)
        await page.evaluate("""async () => (await import("/console/static/js/area.js")).saveArea("work")""")
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=10)
        await asyncio.wait_for(work_inbox.wait(), timeout=10)
        await expect(office.locator(".vo-scope")).to_contain_text("Работа")
        await expect(office.locator("[data-vo-metric=inbox]")).to_have_attribute("data-state", "fresh")
        await expect(office.locator("[data-vo-room=dot]")).not_to_be_visible()
        await expect(office.locator(".vo-feed li")).to_have_count(0)
        await office.locator("[data-vo-zone=dispatch]").click()
        passport = office.locator(".vo-passport")
        await expect(passport).to_be_visible()
        await expect(passport).to_contain_text("0")
        for marker in ("SYNTHETIC_PRIVATE_HOST", "SYNTHETIC_PRIVATE_MODEL"):
            await expect(office).not_to_contain_text(marker)
        assert not errors
    finally:
        release.set()
        await page.context.close()
