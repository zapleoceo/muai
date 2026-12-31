"""Стол не ждёт книгу имён, а поздние имена появляются без второго чтения ленты."""
from __future__ import annotations

import asyncio

import pytest
import test_console_browser as browser
from test_console_live_store_browser import chromium, new_page, served  # noqa: F401

expect = browser.playwright.expect
pytestmark = pytest.mark.asyncio


async def test_the_desk_shows_before_the_names_and_then_takes_them(served, chromium):  # noqa: F811
    context, page, problems = await new_page(chromium, served, 1280)
    release = asyncio.Event()
    reads: list[str] = []

    async def names(route):
        await release.wait()
        await route.fulfill(json={"claude/acer_office": "Claude, Acer: Офис"})

    async def activity(route):
        reads.append(route.request.url)
        await route.fulfill(json={"generated_at": "2026-12-31T03:00:00", "items": [
            {"id": 1, "at": "2026-12-31T02:59:00", "kind": "progress", "label": "Ход работы", "room": "main",
             "task_id": "T-1", "title": "Задача", "text": None, "agent": "claude", "session": "acer_office"}]})

    await context.route("**/console/api/names", names)
    await context.route("**/console/api/activity", activity)
    await page.goto(f"{served}/console/")
    await page.locator(".vo-office [data-vo-control=events]").click()
    line = page.locator("#launcher [data-vo-department-detail=events] .vo-dept-leases li")
    await expect(line).to_be_visible()
    who = line.locator("small b")
    await expect(who).to_have_text("claude")
    await line.evaluate("node => { node.sameNode_ = true; }")
    before = len(reads)
    release.set()
    await expect(who).to_have_text("Claude, Acer: Офис")
    assert await line.evaluate("node => node.sameNode_ === true")  # строка та же, мерцания нет
    assert len(reads) == before
    assert problems == []
    await context.close()
