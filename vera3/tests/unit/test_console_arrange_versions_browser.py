# ruff: noqa: F811 - browser fixtures come from test_console_browser
"""Versioned arrange writes through the actual console prefs API."""
from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from dashboard.console.pages import STATIC_VERSION
from test_console_arrange_browser import DOCK
from test_console_browser import (  # noqa: F401
    chromium,
    console_token,
    playwright,
    served,
    session,
    studio_api,
)

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page, Response, Route

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("width", [390, 1280])]
PREFS = "**/api/prefs/dock"
CONFLICT = "Порядок уже изменили в другой вкладке."
OFFLINE = "Порядок не сохранился."
RESET_OFFLINE = "Порядок не сбросился."


@pytest_asyncio.fixture
async def desk(chromium: Browser, served: str, width: int) -> BrowserContext:
    context = await chromium.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.route(re.compile(r"/console/api/studio/"), studio_api)
    # Keep a stale tab deterministically; the test observes the 409 recovery, not SSE ordering.
    await context.add_init_script("window.EventSource = class extends EventTarget { close() {} };")
    return context  # the browser fixture closes it: closing here may cut a route.fetch short


async def open_tab(context: BrowserContext, served: str) -> Page:
    page = await context.new_page()
    await page.goto(f"{served}/console/#summary", wait_until="domcontentloaded")
    await page.locator("#dock [data-id='vera']").wait_for()
    # Wait until the lazy desktop has registered its group and started its final preferences read.
    await page.locator(".desk-grid > .desk-metrics").wait_for(state="attached")
    # The address with the build number is the module the page itself runs; without it this would be a second copy.
    module = f"/console/static/{STATIC_VERSION}/js/shell/arrange.js"
    await page.evaluate("async module => (await import(module)).reloadArrangement()", module)
    return page


async def expect_order(page: Page, order: list[str]) -> None:
    await page.wait_for_function(f"expected => JSON.stringify(({DOCK})()) === JSON.stringify(expected)", arg=order)


async def move(page: Page, item: str, direction: str = "Right") -> None:
    await page.locator(f"#dock [data-id='{item}']").press(f"Control+Shift+Arrow{direction}")


async def saved(response: Response, previous: str | None) -> str:
    assert response.request.post_data_json["updated_at"] == previous
    assert response.ok, await response.text()
    return (await response.json())["versions"]["dock"]


async def seed(page: Page) -> tuple[list[str], list[str], str]:
    default = await page.evaluate(DOCK)
    async with page.expect_response(PREFS) as answer:
        await move(page, default[0])
    version = await saved(await answer.value, None)
    changed = [default[1], default[0], *default[2:]]
    await expect_order(page, changed)
    return default, changed, version


async def reset(page: Page) -> None:
    await page.get_by_role("button", name="Окна", exact=True).click()
    await page.get_by_text("Сбросить размеры", exact=True).click()


async def test_replaced_preferences_read_waits_for_the_current_read(desk: BrowserContext, served: str) -> None:
    page = await desk.new_page()
    base = f"{served}/console/static/{STATIC_VERSION}/js"
    await page.goto(f"{base}/api.js")
    result = await page.evaluate("""async base => {
      const { api } = await import(base + "/api.js");
      const { reloadArrangement } = await import(base + "/shell/arrange.js");
      const replies = [];
      api.prefs = () => new Promise(resolve => replies.push(resolve));
      let ready = false;
      const first = reloadArrangement().then(() => { ready = true; });
      const latest = reloadArrangement();
      replies[0]({ prefs: {}, versions: {} });
      await new Promise(resolve => setTimeout(resolve, 0));
      const readyBeforeLatest = ready;
      replies[1]({ prefs: {}, versions: {} });
      await Promise.all([first, latest]);
      return { readyBeforeLatest, ready };
    }""", base)
    assert result == {"readyBeforeLatest": False, "ready": True}


async def test_stale_tab_adopts_server_order(desk: BrowserContext, served: str) -> None:
    first = await open_tab(desk, served)
    default, shared, version = await seed(first)
    stale = await open_tab(desk, served)
    await expect_order(stale, shared)
    await first.bring_to_front()
    async with first.expect_response(PREFS) as answer:
        await move(first, shared[0])
    latest = await saved(await answer.value, version)
    assert latest != version
    await expect_order(first, default)

    await stale.bring_to_front()
    async with stale.expect_response(PREFS) as answer:
        await move(stale, shared[1])
    conflict = await answer.value
    assert conflict.request.post_data_json["updated_at"] == version
    assert conflict.status == 409
    await playwright.expect(stale.locator("#toast")).to_have_text(CONFLICT)
    await expect_order(stale, default)


async def test_three_fast_moves_send_the_latest_version_in_order(desk: BrowserContext, served: str) -> None:
    page = await open_tab(desk, served)
    default = await page.evaluate(DOCK)
    first_started, release_first, third_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    writes, results = [], []

    async def hold(route: Route) -> None:
        writes.append(route.request.post_data_json)
        if len(writes) == 1:
            first_started.set()
            await release_first.wait()
        response = await route.fetch()
        results.append((response.status, await response.json()))
        await route.fulfill(response=response)
        if len(results) == 3:
            third_done.set()

    await page.route(PREFS, hold)
    await move(page, default[0])
    try:
        async with asyncio.timeout(10):
            await first_started.wait()
        await move(page, default[0])
        await move(page, default[0])
        assert len(writes) == 1
    finally:
        release_first.set()
    async with asyncio.timeout(10):
        await third_done.wait()

    assert [status for status, _ in results] == [200, 200, 200], results
    versions = [body["versions"]["dock"] for _, body in results]
    assert len(set(versions)) == 3
    assert [w["updated_at"] for w in writes] == [None, *versions[:2]]
    expected = [default[1:i + 1] + default[:1] + default[i + 1:] for i in range(1, 4)]
    assert [w["value"]["order"] for w in writes] == expected
    await expect_order(page, expected[-1])


async def test_moves_queued_behind_a_conflict_are_dropped(desk: BrowserContext, served: str) -> None:
    writer = await open_tab(desk, served)
    default, shared, version = await seed(writer)
    page = await open_tab(desk, served)
    await expect_order(page, shared)
    await writer.bring_to_front()
    async with writer.expect_response(PREFS) as write:
        await move(writer, shared[0])
    latest = await saved(await write.value, version)
    await page.bring_to_front()
    first_started, release_first, writes = asyncio.Event(), asyncio.Event(), []

    async def hold(route: Route) -> None:
        writes.append(route.request.post_data_json)
        if len(writes) == 1:
            first_started.set()
            await release_first.wait()
        await route.continue_()

    await page.route(PREFS, hold)
    await move(page, shared[1])
    try:
        async with asyncio.timeout(10):
            await first_started.wait()
        await move(page, shared[1])
        await move(page, shared[1])
    finally:
        release_first.set()
    await playwright.expect(page.locator("#toast")).to_have_text(CONFLICT)
    await expect_order(page, default)
    async with page.expect_response(PREFS) as write:
        await move(page, default[0])
    await saved(await write.value, latest)
    # Writes go one by one, so a dropped move would have been sent before this last one.
    assert [w["updated_at"] for w in writes] == [version, latest]
    await expect_order(page, [default[1], default[0], *default[2:]])


async def test_reset_uses_cas_and_next_insert_uses_null(desk: BrowserContext, served: str) -> None:
    writer = await open_tab(desk, served)
    default, shared, version = await seed(writer)
    page = await open_tab(desk, served)
    await expect_order(page, shared)
    await writer.bring_to_front()
    async with writer.expect_response(PREFS) as write:
        await move(writer, shared[1])
    latest = await saved(await write.value, version)
    server_order = [shared[0], shared[2], shared[1], *shared[3:]]
    await page.bring_to_front()

    async with page.expect_response(PREFS) as reset_reply:
        await reset(page)
    stale = await reset_reply.value
    assert stale.request.post_data_json == {"value": None, "updated_at": version}
    assert stale.status == 409
    await playwright.expect(page.locator("#toast")).to_have_text(CONFLICT)
    await expect_order(page, server_order)

    async with page.expect_response(PREFS) as reset_reply:
        await reset(page)
    current = await reset_reply.value
    assert current.request.post_data_json == {"value": None, "updated_at": latest}
    assert current.ok
    snapshot = await current.json()
    assert "dock" not in snapshot["prefs"] and "dock" not in snapshot["versions"]
    await expect_order(page, default)
    async with page.expect_response(PREFS) as write:
        await move(page, default[0])
    await saved(await write.value, None)


async def test_lost_connection_preserves_optimistic_order_and_allows_reset_retry(desk: BrowserContext, served: str) -> None:
    page = await open_tab(desk, served)
    default, shared, version = await seed(page)

    async def disconnect(route: Route) -> None:
        await route.abort("connectionreset")

    await page.route(PREFS, disconnect)
    async with page.expect_event("requestfailed", lambda request: request.url.endswith("/api/prefs/dock")) as failed:
        await move(page, shared[1])
    assert (await failed.value).post_data_json["updated_at"] == version
    await playwright.expect(page.locator("#toast")).to_have_text(OFFLINE)
    await expect_order(page, [shared[0], shared[2], shared[1], *shared[3:]])

    async with page.expect_event("requestfailed", lambda request: request.url.endswith("/api/prefs/dock")) as failed:
        await reset(page)
    assert (await failed.value).post_data_json == {"value": None, "updated_at": version}
    await playwright.expect(page.locator("#toast")).to_have_text(RESET_OFFLINE)
    await expect_order(page, default)

    await page.unroute(PREFS, disconnect)
    async with page.expect_response(PREFS) as retry:
        await reset(page)
    response = await retry.value
    assert response.request.post_data_json == {"value": None, "updated_at": version}
    assert response.ok
    assert "dock" not in (await response.json())["versions"]
    await page.reload()
    await expect_order(page, default)
