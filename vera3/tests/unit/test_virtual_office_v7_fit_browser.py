"""V7 visual acceptance uses the real launcher and only synthetic fixtures."""
from __future__ import annotations

import re

import pytest
import test_virtual_office_browser as fixture
from playwright.async_api import expect
from test_virtual_office_people_browser import _routes

served = fixture.served
chromium = fixture.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("width", "height"), [(375, 840), (768, 840), (1280, 840), (1363, 936), (1440, 840)])
async def test_fit_shows_one_panorama_and_responsive_workplaces(served, chromium, width, height):
    routes = _routes()
    base = routes["**/console/api/queue/board"]

    async def board(route):
        async def answer(json):
            lead = next(item for item in json["items"] if item["task_id"] == "T-1")
            lead.update(held_since="2027-01-02T09:05:00Z", forecast_at="2027-01-03T18:45:00Z")
            extra = []
            for number in range(80, 87):
                key = f"D-{number}"
                extra.append({**lead, "task_id": key, "task_number": number,
                              "title": "Synthetic workload", "public_route": {"room": "main",
                              "task_id": key, "title": "Synthetic workload"}})
            await route.fulfill(json={**json, "items": [*json["items"], *extra]})
        await base(type("Relay", (), {"fulfill": staticmethod(answer)}))

    routes["**/console/api/queue/board"] = board
    page, errors = await fixture._open(chromium, served, width, {
        "inbox_error": False, "height": height, "routes": routes,
    })
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-person")).to_have_count(11)
        await expect(office.locator(".vo-scene [data-zone]")).to_have_count(17)
        await expect(office.locator(".vo-lanes [data-port]").first).to_be_attached()
        await office.get_by_role("button", name="Вписать", exact=True).click()
        await page.wait_for_function("""() => {
          const v=document.querySelector('.vo-viewport'), m=v.querySelector('.vo-map');
          return m.getBoundingClientRect().height<=v.clientHeight+1 &&
            m.getBoundingClientRect().width<=v.clientWidth+1;
        }""")
        stats = await office.evaluate(r"""el => {
          const map=el.querySelector('.vo-map'), viewport=el.querySelector('.vo-viewport');
          const scene=map.querySelector('.vo-scene'), bounds=scene.getBoundingClientRect();
          const zones=[...scene.querySelectorAll('[data-zone]')];
          const active=[...scene.querySelectorAll('.vo-desks > li[data-seat]:not([data-compact])')];
          const compact=[...scene.querySelectorAll('.vo-desks > li[data-compact]')];
          const contains=(a,b)=>b.left>=a.left-1 && b.right<=a.right+1 &&
              b.top>=a.top-1 && b.bottom<=a.bottom+1;
          const rail=scene.parentElement.querySelector('.vo-lanes');
          const rect=viewport.getBoundingClientRect();
          return {active:active.length,
            filled:active.every(n=>{
              const row=active.filter(other=>other.getBoundingClientRect().top===n.getBoundingClientRect().top);
              return Math.abs(Math.max(...row.map(other=>other.getBoundingClientRect().right))
                - n.parentElement.getBoundingClientRect().right)<=1;
            }),
            wide:[...scene.querySelectorAll('.vo-desks > [data-wide]')].map(n=>({
              full:Math.abs(n.offsetWidth-n.parentElement.clientWidth)<=1,
              columns:new Set([...n.querySelectorAll('[data-vo-card]')].map(c=>c.offsetLeft)).size,
              heads:[...n.querySelectorAll('.vo-timing-head')].filter(c=>c.offsetHeight).length})),
            timestamps:[...scene.querySelectorAll('.vo-desks time')].map(t=>{
              const range=document.createRange(); range.selectNodeContents(t);
              return range.getClientRects().length===1 && t.parentElement.scrollWidth<=t.parentElement.clientWidth+1;
            }),compact:compact.map(n=>n.offsetHeight),
            zones:zones.every(n=>contains(bounds,n.getBoundingClientRect())),
            fits:contains(rect,bounds), firstScreen:bounds.bottom<=innerHeight-10 && bounds.top>=0, sceneRect:[bounds.top,bounds.bottom],
            shape:rail.querySelectorAll('path[data-rail]').length,
            ports:[...new Set([...rail.querySelectorAll('[data-port]')].map(n=>n.dataset.port))].length,
            orthogonal:[...rail.querySelectorAll('path')].every(n=>/^M[\d .-]+(?:L[\d .-]+)+$/.test(n.getAttribute('d'))),
            visibleFurniture:[...scene.querySelectorAll('.vo-rig,.vo-art')].filter(n=>getComputedStyle(n).display!=='none').length,
            rows:active.map(n=>({height:n.offsetHeight, cards:n.querySelectorAll('[data-vo-card]').length})),
            desktop:getComputedStyle(scene).gridTemplateAreas.includes('left mid right'),
            scale:map.getBoundingClientRect().width/map.offsetWidth, natural:[map.offsetWidth,map.offsetHeight],
            viewport:[viewport.clientWidth,viewport.clientHeight], columns:[...scene.querySelectorAll('.vo-column')].map(n=>[n.className,n.offsetWidth,n.offsetHeight]),
            dimensions:zones.map(n=>[n.dataset.zone,n.offsetWidth,n.offsetHeight])};
        }""")
        assert stats["zones"] and stats["fits"], stats
        assert stats["ports"] == 17 and stats["shape"] >= 1 and stats["orthogonal"], stats
        assert stats["active"] and stats["filled"], stats
        assert stats["timestamps"] and all(stats["timestamps"]), stats
        assert stats["wide"] and all(seat["full"] and seat["heads"] == seat["columns"] for seat in stats["wide"]), stats
        assert {seat["columns"] for seat in stats["wide"]} == {1 if width == 375 else 2}, stats
        assert stats["compact"] and max(stats["compact"]) <= 40, stats
        busy = max(stats["rows"], key=lambda row: row["cards"])
        assert busy["cards"] >= 7 and busy["height"] > min(row["height"] for row in stats["rows"]), stats
        assert stats["visibleFurniture"] == 0, stats
        assert stats["desktop"] == (width >= 1280), stats
        if width == 1363:
            assert stats["firstScreen"] and 0.60 <= stats["scale"] <= 1, str(stats)
        assert await fixture.browser.no_sideways_scroll(page)
        await fixture.browser.shot(page, f"office-v7-fit-{width}x{height}")
        zoom = office.get_by_role("button", name="Увеличить полотно", exact=True)
        for _ in range(3):
            await zoom.click()
        await expect(office.locator(".vo-zoom output")).to_have_text(re.compile(r"\d+%"))
        assert await office.locator(".vo-map").evaluate(
            "(n,s)=>n.getBoundingClientRect().width/n.offsetWidth>s", stats["scale"])
        assert await fixture.browser.no_sideways_scroll(page)
        await office.get_by_role("button", name="Вписать", exact=True).click()
        assert await office.locator(".vo-viewport").evaluate(
            "e=>e.scrollWidth<=e.clientWidth+1 && e.scrollHeight<=e.clientHeight+1")
        await page.emulate_media(reduced_motion="reduce")
        await expect(office.locator(".vo-matrix-dot").first).to_be_attached()
        assert await office.locator(".vo-matrix-dot").first.evaluate(
            "n=>getComputedStyle(n).animationName") == "none"
        assert not errors
    finally:
        await page.context.close()
