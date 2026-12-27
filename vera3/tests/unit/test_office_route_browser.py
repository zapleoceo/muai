"""Общая карта Офиса: свежие ответы, маршруты и раскрытие карточек."""
from __future__ import annotations

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_virtual_office_browser import _open

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1280])
async def test_routes_in_both_windows(served, chromium, width):
    page, errors = await _open(chromium, served, width, {"inbox_error": False, "undecided": 14, "scope_board": True,
                                                       "new_event": {"id": "w", "task_id": "FIXTURE-SAME"}})
    try:
        for selector in ("#launcher", ".ag-routes"):
            if selector == ".ag-routes":
                await page.evaluate("location.hash='agents-live'")
            route = page.locator(selector + " .or-live")
            await expect(route.locator(".or-in strong")).to_have_text("14")
            await expect(route.locator(".or-finance .or-title strong")).to_have_text("1")
            await expect(route.locator(".or-development strong")).to_have_text("1")
            await expect(route.locator(".or-last")).to_contain_text("передал")
            await route.locator(".or-dev").click()
            await expect(route.locator(".or-list")).to_contain_text("WORK_ROW_SENTINEL")
            await expect(route.locator(".or-list")).not_to_contain_text("PERSONAL_ROW_SENTINEL")
            await route.locator(".or-finance").click()
            await expect(route.locator(".or-list")).to_contain_text("Нет рабочих карточек")
            await expect(route).not_to_contain_text("PERSONAL_ROW_SENTINEL")
            await expect(route).not_to_contain_text("other-fixture")
            await route.locator(".or-list").get_by_text("Закрыть", exact=True).click()
            await route.locator(".or-worker0").click()
            await expect(route.locator(".or-list")).to_contain_text("WORK_ROW_SENTINEL")
            await route.locator(".or-send").click()
            await expect(route.locator(".or-list")).to_contain_text("нет назначенных исходящих")
            await route.locator(".or-send").click()
            assert await browser.no_sideways_scroll(page)
            await browser.shot(page, f"office-route-{width}-{selector[1:]}")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_route_counts_and_sla(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        result = await page.evaluate("""async () => {
          const {routeState,routeSla,routeGroups}=await import('./static/js/shell/office-route-data.js');
          const holder={agent:'dot'}, item={holder,state:'in_progress',board_stage:'work'};
          const cards=[item,{...item,board_stage:'waiting'},{...item,board_stage:'stuck'},
            {state:'unassigned'},{...item,review:'check'},{...item,review:'passed'}];
          const g=routeGroups({items:cards});
          return [g.dev.map(routeState),g.check.length,g.release.length,g.queue.map(routeState),
            routeSla({total:10,in_time_share:0.9,target_ms:60000}).target,routeSla({}).percent,
            routeGroups(null)];
        }""")
        assert result == [["work", "wait", "problem"], 1, 1, ["wait"], "за 60 с", "—", None]
        assert not errors
    finally:
        await page.context.close()

@pytest.mark.asyncio
async def test_only_confirmed_transfer_moves(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        await page.emulate_media(reduced_motion="no-preference")
        marks = await page.evaluate("""async () => {
          const {officeRoute}=await import('./static/js/shell/office-route.js');
          let clicked;
          const route=officeRoute({task:(room,id)=>{clicked=[room,id];}});
          document.body.append(route.root);
          const event={source:{agent:'pm'},target:{agent:'codex',session:'second'},room:'main',task_id:'one',
                       title:'Карточка',at:new Date().toISOString()};
          function update(transfers,sessionless=false) {
            const items=['first','second'].map(session=>({
              area:'work',room:'main',task_id:session==='first'?'one':'two',holder:{agent:'codex',session},state:'in_progress'}));
            if (sessionless) for (const item of items) item.holder={agent:'codex',reference:item.task_id};
            route.update({board:{items},activity:{transfers},nameOf:a=>a.agent});
            return [!!route.root.querySelector('.or-last'),!!route.root.querySelector('.or-flight')];
          }
          const initial=update([{...event,room:'other',id:'private',kind:'handoff_accept'}]);
          const portrait=route.root.querySelector('.or-pm img');
          if (!portrait.src.startsWith(new URL('library/avatars/',document.baseURI).href)) throw Error(portrait.src);
          portrait.dispatchEvent(new Event('error'));
          if (!portrait.hidden) throw Error('fallback');
          const edge={...event,target:{agent:'codex'},id:'missing',kind:'handoff_accept'};
          const ambiguous=update([edge],true);
          route.root.querySelector('.or-last').click();
          return [initial,ambiguous,clicked,update([{...event,target:{agent:'codex',session:'absent'},id:'x',kind:'handoff_accept'}]),update([{...event,id:'a',kind:'handoff_offer'}]),
            update([{...event,id:'b',kind:'handoff_accept'}])];
        }""")
        assert marks == [[False, False], [True, False], ["main", "one"], [True, False], [False, False], [True, True]]
        assert not errors
    finally:
        await page.context.close()
