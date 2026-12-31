"""K3 в настоящем браузере: коннекторы N из M, лимиты исполнителей."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta

import pytest
import test_console_browser as browser
from hub_support import HUB_KEY, SECRET
from playwright.async_api import expect
from room_kit import signal_key
from test_console_browser import open_console
from test_office_passport import _ctx
from vera_mcp import office_executor_tools as tools
from vera_mcp.office_passport_types import AccountClaim, LimitWindow, ModelClaim
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.hub.repo_categories import save_category
from vera_shared.hub.repo_upstreams import save_upstream, set_health
from vera_shared.hub.spec import UpstreamSpec
from vera_shared.office import live_signal
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def seed_hub() -> None:
    await save_category("memory", "Память", 10)
    kinds = {"memory": "ok", "catalog": "down", "telegram": "off"}
    for slug, kind in kinds.items():
        uid = await save_upstream(UpstreamSpec(
            "vera", slug, title=slug.capitalize(), category_id="memory", enabled=kind != "off",
            url=f"https://hub.example/{SECRET}"))
        if kind != "off":
            await set_health(uid, kind, "" if kind == "ok" else f"down: upstream HTTP 503 {SECRET}")


async def seed_limits(monkeypatch) -> None:
    monkeypatch.setenv(tools.ENV, "claude")
    issued = await register_instance(principal="claude", label="Сессия K3")
    await tools.office_hello(
        _ctx("claude"), issued["instance"], "claude-code", "acer", account="claude",
        registration_version=3, model=ModelClaim(declared="opus-5.5"), plan="Max",
        provider_account=AccountClaim(provider="anthropic", label="k3@example.invalid"))
    await tools.office_report(
        _ctx("claude"), issued["instance"], limits_source="get_usage",
        limits=[LimitWindow(window="5-hour limit", percent_used=74, measured_at=datetime.now(UTC))])


async def test_dashboard_tiles_and_limits(served, chromium, sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    await seed_hub()
    await seed_limits(monkeypatch)
    page, problems = await open_console(chromium, served, 1280)
    await page.locator("#launcher .desk-metrics").scroll_into_view_if_needed()  # ниже экрана плитки не читаются
    tile = page.locator("#launcher .desk-metric").filter(has_text="Коннекторы")
    await tile.get_by_text("1 из 3", exact=True).wait_for()
    assert "Не работают" in await tile.inner_text()
    assert "Не подключены: 1" in await tile.inner_text()
    await tile.click()
    listing = page.locator(".desk-down [data-key='vera/catalog']")
    await listing.wait_for()
    shown = await page.locator(".desk-down").inner_text()
    assert "недоступен (HTTP 503)" in shown and "выключен" in shown
    inactive = page.get_by_role("list", name="Не подключены", exact=True)
    assert await inactive.locator("[data-key='vera/telegram']").count() == 1
    assert await inactive.locator("[data-key='vera/catalog']").count() == 0
    for banned in (SECRET, "hub.example", "https://"):
        assert banned not in shown and banned not in await page.content()
    await page.keyboard.press("Escape")
    await page.locator(".desk-metric[aria-controls='desk-people']").click()
    limits = page.locator("#launcher .desk-limit")
    await limits.filter(has_text="5-hour limit: 74%").wait_for()
    assert problems == []


async def test_a_presence_change_does_not_drop_the_answer_of_the_other_tiles(served, chromium):
    issued = await register_instance(principal="codex", session="Codex Sol", client_info={"executor_model": "gpt-6.2-sol"})
    release = asyncio.Event()
    context = await chromium.new_context(viewport={"width": 1280, "height": 900})
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(), "url": served}])

    async def slow(route):
        await release.wait()
        await route.continue_()

    await context.route(re.compile(r"/console/api/sla\b"), slow)
    page = await context.new_page()
    try:
        await page.goto(f"{served}/console/")
        await page.locator("#launcher .desk-metrics").scroll_into_view_if_needed()  # ниже экрана плитки не читаются
        people = page.locator(".desk-metric[aria-controls='desk-people'] strong")
        await expect(people).to_have_text("1", timeout=9000)
        for attempt in range(4):  # a change made before the stream has its first cursor is not announced
            await live_signal.record({signal_key(issued): "working"}, "codex")
            await page.wait_for_timeout(1000 * (attempt + 1))
            await live_signal.record({signal_key(issued): "closed"}, "codex")
            await page.wait_for_timeout(3000)
            if await people.inner_text() == "0":
                break
        await expect(people).to_have_text("0", timeout=16000)  # плитка читается не чаще раза в 15 с
        release.set()
        sla = page.get_by_role("region", name="SLA", exact=True)
        await sla.scroll_into_view_if_needed()
        await expect(sla.get_by_role("button").filter(has_text="Входящие")).to_contain_text("≤", timeout=9000)
        assert (await sla.bounding_box())["width"] < (await page.locator(".desk-grid").bounding_box())["width"]
    finally:
        release.set()
        await context.close()


async def test_an_unknown_session_is_not_listed_as_gone(served, chromium, sqlite_db):
    quiet = await register_instance(principal="codex", session="Quiet", client_info={"executor_model": "gpt-6.2-sol"})
    closed = await register_instance(principal="claude", session="Closed", client_info={"executor_model": "opus-5.5"})
    async with sqlite_db() as db:
        for one in (quiet, closed):
            (await db.get(Instance, one["instance_id"])).last_seen_at = utc_naive_now() - timedelta(hours=1)
    await live_signal.record({signal_key(closed): "closed"}, "claude")
    page, problems = await open_console(chromium, served, 1280, "#disconnected")
    for word in ("Неизвестно", "Не на связи"):
        section = page.get_by_role("region", name=word, exact=True)
        await expect(section.locator(".ag-presence")).to_have_text([word])
        await expect(page.get_by_role("button", name=f"{word} · 1", exact=True)).to_be_visible()
    await browser.shot(page, "unknown-sessions-1280")
    assert problems == []
    await page.context.close()


async def test_connector_tile_groups_missing_setup_and_waiting_without_an_outage(served, chromium, sqlite_db):
    ready = await save_upstream(UpstreamSpec("vera", "memory", url="http://fixture"))
    await set_health(ready, "ok")
    await save_upstream(UpstreamSpec("vera", "calendar", url="http://fixture"))
    await save_upstream(UpstreamSpec("personal", "telegram", enabled=False))
    await save_upstream(UpstreamSpec("sniffer", "catalog", url="https://fixture.example/mcp", auth_kind="bearer"))
    page, problems = await open_console(chromium, served, 375)
    await page.locator("#launcher .desk-metrics").scroll_into_view_if_needed()  # ниже экрана плитки не читаются
    tile = page.locator("#launcher .desk-metric").filter(has_text="Коннекторы")
    await tile.get_by_text("1 из 4", exact=True).wait_for()
    assert await tile.evaluate("e => e.style.getPropertyValue('--share')") == "25%"
    assert "Работают 1 из 4" in await tile.get_attribute("aria-description")
    assert await tile.get_attribute("data-tone") != "warn"
    detail = await tile.inner_text()
    assert "Не подключены: 2" in detail and "Ждут проверки: 1" in detail and "Не работают" not in detail
    await tile.click()
    assert await page.get_by_role("list", name="Не подключены", exact=True).locator("li").count() == 2
    assert await page.get_by_role("list", name="Ждут проверки", exact=True).locator("li").count() == 1
    assert not await page.get_by_role("list", name="Не работают", exact=True).count()
    assert not problems


async def test_hub_signal_refreshes_tile_and_visible_connectors(served, chromium, sqlite_db):
    uid = await save_upstream(UpstreamSpec("vera", "memory", title="Memory", url="http://fixture"))
    await set_health(uid, "ok", tool_count=4)
    page, problems = await open_console(chromium, served, 1280)
    await page.add_init_script("""window.EventSource = class extends EventTarget {
      constructor() { super(); window.liveHub = this; }
      close() {}
    }""")
    await page.reload()
    await page.locator("#launcher .desk-metrics").scroll_into_view_if_needed()  # ниже экрана плитки не читаются
    tile = page.locator("#launcher .desk-metric").filter(has_text="Коннекторы")
    await tile.get_by_text("1 из 1", exact=True).wait_for(state="attached")
    await page.evaluate("location.hash = 'hub'")
    window = browser.window(page, "office")
    await window.get_by_text("4 инструмента", exact=True).wait_for()
    search = window.get_by_role("searchbox")
    await search.fill("Memory")
    await set_health(uid, "down", "down: upstream HTTP 503")
    await page.evaluate("""liveHub.dispatchEvent(new MessageEvent("change", {
      data: JSON.stringify({topic: "hub", cursor: "second"}), lastEventId: "2"
    }))""")
    await tile.get_by_text("0 из 1", exact=True).wait_for(state="attached", timeout=2000)
    row = window.locator(".cn-row[data-key='vera/memory']")
    await row.get_by_text("Не отвечает", exact=True).wait_for(timeout=2000)
    assert await search.input_value() == "Memory" and await search.evaluate("e => document.activeElement === e")
    assert not problems
