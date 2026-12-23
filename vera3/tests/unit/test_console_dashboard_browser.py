"""K3 в настоящем браузере: коннекторы N из M, лимиты исполнителей, быстрый фильтр, «Застряли»."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import test_console_browser as browser
from hub_support import HUB_KEY, SECRET
from test_console_browser import open_console, view
from test_office_passport import _ctx
from vera_mcp import office_executor_tools as tools
from vera_mcp.office_passport_types import AccountClaim, LimitWindow, ModelClaim
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.hub.repo_categories import save_category
from vera_shared.hub.repo_upstreams import save_upstream, set_health
from vera_shared.hub.spec import UpstreamSpec
from vera_shared.room import tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
FILTER_BUDGET_MS = 100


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


async def seed_cards(sqlite_db) -> None:
    for name, title in (("T-silent", "Молчит три часа"), ("T-waiting", "Ждёт срока"),
                        ("T-active", "С живой арендой")):
        await tasks.claim(room="main", task_id=name, agent="codex", lease_seconds=36000,
                          session="s-2", title=title)
    now = utc_naive_now()
    async with sqlite_db() as db:
        for name, until in (("T-silent", None), ("T-active", None), ("T-waiting", now + timedelta(hours=5))):
            card = await db.get(RoomTaskRow, ("main", name))
            card.last_progress_at, card.waiting_until = now - timedelta(hours=3), until
            if name == "T-silent":
                card.lease_until = now - timedelta(hours=2)
        await db.commit()


async def test_dashboard_tiles_limits_and_honest_stuck(served, chromium, sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    await seed_hub()
    await seed_limits(monkeypatch)
    await seed_cards(sqlite_db)
    page, problems = await open_console(chromium, served, 1280)
    tile = page.locator("#launcher .desk-metric").filter(has_text="Коннекторы")
    await tile.get_by_text("1 из 2", exact=True).wait_for()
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
    summary = view(page, "summary")
    lane = summary.locator("[data-lane=stuck]")
    await lane.locator("[data-key='[\"main\",\"T-silent\"]']").wait_for()
    assert await lane.locator(".lane-head b").inner_text() == "1"
    assert "проверить прогресс 1" in await lane.locator(".lane-note").inner_text()
    assert await lane.locator("[data-key='[\"main\",\"T-waiting\"]']").count() == 0
    waiting = summary.locator("[data-lane=waiting]")
    assert await waiting.locator(".lane-head b").inner_text() == "1"
    assert await waiting.get_by_text("Ждёт срока", exact=True).count() == 1
    assert problems == []


async def test_connector_tile_groups_missing_setup_and_waiting_without_an_outage(served, chromium, sqlite_db):
    ready = await save_upstream(UpstreamSpec("vera", "memory", url="http://fixture"))
    await set_health(ready, "ok")
    await save_upstream(UpstreamSpec("vera", "calendar", url="http://fixture"))
    await save_upstream(UpstreamSpec("personal", "telegram", enabled=False))
    await save_upstream(UpstreamSpec("sniffer", "catalog", url="https://fixture.example/mcp", auth_kind="bearer"))
    page, problems = await open_console(chromium, served, 375)
    tile = page.locator("#launcher .desk-metric").filter(has_text="Коннекторы")
    await tile.get_by_text("1 из 2", exact=True).wait_for()
    assert await tile.get_attribute("data-tone") != "warn"
    detail = await tile.inner_text()
    assert "Не подключены: 2" in detail and "Ждут проверки: 1" in detail and "Не работают" not in detail
    await tile.click()
    assert await page.get_by_role("list", name="Не подключены", exact=True).locator("li").count() == 2
    assert await page.get_by_role("list", name="Ждут проверки", exact=True).locator("li").count() == 1
    assert not await page.get_by_role("list", name="Не работают", exact=True).count()
    assert not problems


@pytest.mark.parametrize("width", [375, 1280])
async def test_kanban_area_filter_answers_within_budget(served, chromium, sqlite_db, width):
    await seed_cards(sqlite_db)
    page, problems = await open_console(chromium, served, width)
    summary = view(page, "summary")
    await summary.locator("[data-lane=stuck] .ticket").first.wait_for()
    await page.wait_for_timeout(300)
    elapsed = await page.evaluate("""() => new Promise(done => {
        const picker = document.querySelector('#launcher [aria-label="Область карты"]');
        const office = document.querySelector('#launcher .vo-office');
        const start = performance.now();
        new MutationObserver((_, watch) => {
            if (picker.value === 'work' && office.dataset.voScope === 'work'
                && !document.getElementById('vo-unified-dashboard')) {
                watch.disconnect();
                done(performance.now() - start);
            }
        }).observe(document.querySelector('#launcher'), {subtree: true, childList: true, attributes: true});
        picker.value = 'work';
        picker.dispatchEvent(new Event('change', {bubbles: true}));
        setTimeout(() => done(-1), 3000);
    })""")
    assert 0 <= elapsed <= FILTER_BUDGET_MS
    assert problems == []


async def test_stuck_lane_says_no_data_instead_of_the_old_rule(served, chromium, sqlite_db):
    await seed_cards(sqlite_db)
    context = await chromium.new_context(viewport={"width": 1280, "height": 800})
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE,
                                "value": browser.console_token(), "url": served}])
    await context.route("**/api/stuck", lambda route: route.fulfill(status=500, body="boom"))
    page = await context.new_page()
    await page.goto(f"{served}/console/#summary")
    lane = view(page, "summary").locator("[data-lane=stuck]")
    await lane.get_by_text("Нет данных", exact=True).wait_for()
    assert await lane.locator(".lane-head b").inner_text() == "—"
    assert await lane.locator(".ticket").count() == 0
    await context.close()


async def test_hub_signal_refreshes_tile_and_visible_connectors(served, chromium, sqlite_db):
    uid = await save_upstream(UpstreamSpec("vera", "memory", title="Memory", url="http://fixture"))
    await set_health(uid, "ok", tool_count=4)
    page, problems = await open_console(chromium, served, 1280)
    await page.add_init_script("""window.EventSource = class extends EventTarget {
      constructor() { super(); window.liveHub = this; }
      close() {}
    }""")
    await page.reload()
    tile = page.locator("#launcher .desk-metric").filter(has_text="Коннекторы")
    await tile.get_by_text("1 из 1", exact=True).wait_for(state="attached")
    await page.evaluate("location.hash = 'hub'")
    window = browser.window(page, "vera")
    await window.get_by_text("Инструментов 4", exact=False).wait_for()
    search = window.get_by_role("searchbox")
    await search.fill("Memory")
    await set_health(uid, "down", "down: upstream HTTP 503")
    await page.evaluate("""liveHub.dispatchEvent(new MessageEvent("change", {
      data: JSON.stringify({topic: "hub", cursor: "second"}), lastEventId: "2"
    }))""")
    await tile.get_by_text("0 из 1", exact=True).wait_for(state="attached", timeout=2000)
    await window.get_by_text("Не активен", exact=True).wait_for(timeout=2000)
    assert await search.input_value() == "Memory" and await search.evaluate("e => document.activeElement === e")
    assert not problems
