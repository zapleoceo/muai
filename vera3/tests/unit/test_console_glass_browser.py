"""Shared window chrome using isolated local console data."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import test_console_browser as shared
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio

_PROBE = """() => {
  const body = getComputedStyle(document.body);
  const value = name => body.getPropertyValue("--"+name).trim();
  const channel = (hex,i) => parseInt(hex.slice(i,i+2),16)/255;
  const light = hex => [1,3,5].reduce((s,i,j) => {
    const n=channel(hex,i);
    return s+[.2126,.7152,.0722][j]*(n<=.04045?n/12.92:((n+.055)/1.055)**2.4);
  }, .05);
  const contrast = (a,b) => Math.max(light(value(a)),light(value(b)))/Math.min(light(value(a)),light(value(b)));
  const ratios = ["ink","muted","text-3","accent","green","red","serious"].flatMap(
    text=>["bg","surface","control"].map(bg=>contrast(text,bg)));
  ratios.push(contrast("accent-fill","on-accent"),contrast("accent","tint"));
  return {
    scheme:body.colorScheme, min:Math.min(...ratios),
    focus:contrast("focus","surface"),
    theme:document.querySelector('meta[name="theme-color"]').content,
    dock:getComputedStyle(document.querySelector("#dock")).backdropFilter,
    motion:getComputedStyle(document.querySelector("#dock button")).transitionDuration,
    overflow:document.documentElement.scrollWidth>innerWidth,
  };
}"""


@pytest.mark.parametrize("width", [375, 768, 1280])
async def test_glass_window_theme_and_readability(served, chromium, width, sqlite_db):
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "T-free"))
        row.title = "Проверить уведомления"
        await db.commit()
    await tasks.claim(room="main", task_id="T-check", agent="codex", lease_seconds=900,
                      title="Сверить отчёт за неделю", session="s-2")
    page, errors = await shared.open_console(chromium, served, width)
    try:
        await shared.view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
        toggle = page.get_by_role("button", name="Тёмная тема")
        dark = await page.evaluate(_PROBE)
        assert dark["scheme"] == "dark" and dark["theme"] == "#001a44"
        assert not dark["overflow"] and "blur" in dark["dock"]
        assert dark["motion"] == "0s"
        assert dark["min"] >= 4.5 and dark["focus"] >= 3, dark
        await check_desktop(page, width)
        await shared.shot(page, f"desktop-{width}")
        await shared.go(page, "office", "tasks")
        await shared.view(page, "tasks").locator(".kcard").first.wait_for()
        assert await shared.window(page, "office").evaluate("el=>el.scrollWidth<=el.clientWidth+2")
        await shared.shot(page, f"office-{width}")
        await toggle.click()
        assert await page.evaluate("localStorage.getItem('vera-os.dark')") == "false"
        await page.reload()
        await shared.view(page, "tasks").locator(".kcard").first.wait_for()
        light = await page.evaluate(_PROBE)
        assert light["scheme"] == "light" and light["theme"] == "#001a44"
        assert light["min"] >= 4.5 and light["focus"] >= 3, light
        assert await toggle.get_attribute("aria-pressed") == "false"
        await shared.shot(page, f"light-{width}")
        await toggle.click()
        await page.reload()
        await shared.window(page, "office").wait_for()
        assert await toggle.get_attribute("aria-pressed") == "true"
        assert not errors
    finally:
        await page.context.close()


async def check_desktop(page, width):
    now = datetime.now(UTC)

    def ago(minutes):
        return (now - timedelta(minutes=minutes)).isoformat()

    def sample(label, times):
        return {
            "alive": True, "reference": label, "label": label, "status": "busy", "last_seen_at": ago(1),
            "activity": [{"at": ago(n), "kind": "progress", "label": "Отчёт о работе"} for n in times],
        }

    await page.route("**/api/overview", lambda route: route.fulfill(json={
        "generated_at": ago(0), "flow": [], "executors": [],
        "registrations": [sample("Проверка", [49, 31, 18, 9]), sample("Сборка", [43, 21, 15, 4])],
    }))
    await page.route("**/api/sla?days=1", lambda route: route.fulfill(json={
        "inbox": {"share_pct": 96, "within": 24, "total": 25, "target_s": 30},
        "development": {"share_pct": 80, "within": 8, "total": 10, "target_s": 60},
    }))
    await page.reload()
    desk = page.locator("#launcher")
    await desk.locator(".desk-metric.has-share").get_by_text("96%", exact=True).wait_for()
    await desk.locator(".desk-metric[data-tone=warn]").get_by_text("80%", exact=True).wait_for()
    await desk.locator(".desk-agent-history summary").click()
    await desk.locator(".desk-timeline-panel").get_by_text("Сборка", exact=True).wait_for()
    await desk.locator(".desk-volume").first.wait_for()
    assert await desk.locator(".desk-metric").count() == 5
    assert await desk.locator(".desk-gauge").count() == 5
    assert await desk.locator("#desk-people").is_hidden()
    assert await desk.evaluate("el => el.scrollWidth <= el.clientWidth+1"), width


async def test_reduced_transparency_and_high_contrast(served, chromium):
    page, errors = await shared.open_console(chromium, served, 1280, "#tasks")
    try:
        await shared.window(page, "office").wait_for()
        cdp = await page.context.new_cdp_session(page)
        for name, value in (("prefers-reduced-transparency", "reduce"), ("prefers-contrast", "more")):
            await cdp.send("Emulation.setEmulatedMedia", {"features": [{"name": name, "value": value}]})
            assert (await page.evaluate(_PROBE))["dock"] == "none"
            assert await page.locator(".win.front").evaluate("e=>getComputedStyle(e).backdropFilter") == "none"
        await page.emulate_media(forced_colors="active")
        selected = page.locator(".win.front aside .selected").first
        await selected.focus()
        assert await selected.evaluate("e=>getComputedStyle(e).outlineStyle") == "solid"
        assert not errors
    finally:
        await page.context.close()
