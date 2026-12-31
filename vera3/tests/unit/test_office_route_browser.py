"""Общая карта Офиса: свежие ответы, маршруты и раскрытие карточек."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
import test_console_browser as browser
from test_virtual_office_browser import _open
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

expect = browser.playwright.expect
served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1280])
async def test_routes_in_both_windows(served, chromium, width):
    page, errors = await _open(chromium, served, width, {
        "inbox_error": False, "undecided": 14, "pending_undecided": 3, "waiting_decision": 11, "scope_board": True,
        "new_event": {"id": "w", "task_id": "FIXTURE-SAME", "title": "WORK_ROW_SENTINEL"},
    })
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office).to_have_count(1)
        await expect(page.locator("#launcher .or-live")).to_have_count(0)
        entry = office.locator("[data-vo-station=in]")
        await expect(entry.locator(".vo-plaque strong")).to_have_text("3")
        await expect(entry).to_contain_text("Ждут решения: 11")
        await expect(office.locator(".vo-hall h3 strong")).to_have_text("2")
        await expect(office.locator("[data-vo-station=finance]")).to_be_visible()
        await expect(office.locator(".vo-bus .vo-feed button").first).to_contain_text("передал")
        await expect(office.locator(".vo-bus .vo-feed button").first).to_contain_text("WORK_ROW_SENTINEL")
        # Одинаковый номер в двух комнатах не даёт доступа ко второй карточке.
        shared = office.locator('[data-vo-card="FIXTURE-SAME"]')
        await expect(shared).to_have_count(1)
        await expect(shared).to_have_attribute("title", re.compile(r"^main .*WORK_ROW_SENTINEL"))
        await expect(office.locator("[data-place=finance] [data-vo-card]")).to_have_count(0)
        await expect(office.locator('[data-vo-card="FIXTURE-DUET"]')).to_have_count(0)
        await office.locator(".vo-person", has_text="WORK_ROW_SENTINEL").click()
        await expect(office.locator("#vo-dept-detail .vo-card")).to_contain_text("WORK_ROW_SENTINEL")
        await office.locator("[data-vo-control=department-close]").click()
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"office-route-{width}-launcher")

        await page.evaluate("location.hash='agents-live'")
        route = browser.window(page, "team").locator(".ag-routes .or-live")
        await expect(route.locator(".or-in strong")).to_have_text("3")
        await expect(route.locator(".or-in")).to_contain_text("Ждут решения: 11")
        await expect(route.locator(".or-finance .or-title strong")).to_have_text("1")
        await expect(route.locator(".or-development strong")).to_have_text("2")
        await expect(route.locator(".or-last")).to_contain_text("передал")
        await route.locator(".or-dev .or-title").click()
        await expect(route.locator(".or-list")).to_contain_text("WORK_ROW_SENTINEL")
        await expect(route.locator(".or-list")).not_to_contain_text("PERSONAL_ROW_SENTINEL")
        await route.locator(".or-finance").click()
        await expect(route.locator(".or-list")).to_contain_text("Нет открытых карточек для общей карты")
        await expect(route).not_to_contain_text("PERSONAL_ROW_SENTINEL")
        await expect(route).not_to_contain_text("other-fixture")
        await route.locator(".or-list").get_by_text("Закрыть", exact=True).click()
        await route.locator(".or-worker0").click()
        await expect(route.locator(".or-list")).to_contain_text("WORK_ROW_SENTINEL")
        await route.locator(".or-send").click()
        await expect(route.locator(".or-list")).to_contain_text("нет назначенных исходящих")
        await route.locator(".or-send").click()
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"office-route-{width}-ag-routes")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375])
async def test_compact_scene_keeps_station_label_and_count_readable(served, chromium, width):
    page, errors = await _open(chromium, served, width, {"inbox_error": False})
    try:
        scene = page.locator("#launcher .vo-office .vo-scene")
        plaque = scene.locator('[data-vo-station="pm"] .vo-plaque')
        await expect(plaque.locator("b")).to_have_text("Координация")
        await expect(plaque.locator("strong")).to_have_text(re.compile(r"^(\d+|—)$"))
        assert await plaque.evaluate("""el => {
          const label = el.querySelector('b'), count = el.querySelector('strong');
          const range = document.createRange();
          range.selectNodeContents(label);
          const station = el.closest('.vo-station').getBoundingClientRect();
          const columns = getComputedStyle(el.closest('.vo-scene')).gridTemplateColumns.split(' ').length;
          return columns === 2 && range.getClientRects().length === 1 && [label, count].every(node => {
            const rect = node.getBoundingClientRect();
            return rect.left >= station.left - 1 && rect.right <= station.right + 1;
          });
        }""")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_route_counts_and_sla(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        result = await page.evaluate("""async () => {
          const {routeState,routeSla,routeGroups}=await import('./static/js/shell/office-route-data.js');
          const {officeRoute}=await import('./static/js/shell/office-route.js');
          const holder={agent:'dot'}, item={holder,state:'in_progress',board_stage:'work'};
          const legacy={holder,state:'in_progress'};
          const projection=i=>({room:i.room,task_id:i.task_id,title:i.title});
          const waiting={room:'main',task_id:'waiting',area:'work',title:'WAIT_PASSED',state:'waiting',
                         board_stage:'waiting',review:'passed'};
          waiting.public_route=projection(waiting);
          const check={...waiting,task_id:'check',title:'CHECK_PASSED',board_stage:'check',holder};
          check.public_route=projection(check);
          const release={...legacy,board_stage:'release',review:'check'};
          const privateWait={...waiting,room:'private',title:'PRIVATE_WAIT',area:'personal',public_route:null};
          const cards=[item,{...item,board_stage:'waiting'},{...item,board_stage:'stuck'},
            {state:'unassigned'},{...legacy,review:'check'},{...legacy,review:'passed'},waiting,check,release,privateWait];
          const board={items:cards}, g=routeGroups(board);
          let clicked;
          const route=officeRoute({task:(room,id)=>{clicked=[room,id];}});
          document.body.append(route.root);
          route.update({board});
          const waitButton=route.root.querySelector('.or-waiting');
          const waitLabel=waitButton.textContent, waitHint=waitButton.getAttribute('aria-description');
          waitButton.click();
          const waitHeading=route.root.querySelector('.or-list > div > b').textContent;
          const waits=[...route.root.querySelectorAll('.or-list .or-subject')].map(node=>node.textContent);
          route.root.querySelector('.or-list > button').click();
          route.root.querySelector('.or-check').click();
          const checks=[...route.root.querySelectorAll('.or-list .or-subject')].map(node=>node.textContent);
          route.root.remove();
          return [g.dev.map(routeState),g.check.length,g.release.length,g.queue.map(routeState),
            routeSla({total:10,in_time_share:0.9,target_ms:60000}).target,routeSla({}).percent,
            routeGroups(null),waits,checks,clicked,waitLabel,waitHint,waitHeading];
        }""")
        assert result == [["work", "wait", "problem"], 2, 2, ["wait", "wait", "wait"], "за 60 с", "—", None,
                          ["WAIT_PASSED"], ["CHECK_PASSED"], ["main", "waiting"],
                          "Ждут · 3",
                          "Карточки в колонке «Ждут», включая вопросы владельцу. Паузы отдельно.", "Ждут"]
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_waiting_matches_both_widget_counts_and_lists(served, chromium):
    def card(key, stage, state, **extra):
        item = {"room": "main", "task_id": key, "title": key, "area": "work", "state": state,
                "board_stage": stage, **extra}
        item["public_route"] = {k: item[k] for k in ("room", "task_id", "title")}
        return item

    wanted = [
        card("WAIT_TYPED", "waiting", "waiting"),
        card("WAIT_OWNER", "me", "needs_owner", asks_owner=True),
        card("WAIT_LEGACY", None, "waiting"),
        card("WAIT_LEGACY_HANDOFF", None, "handoff_pending"),
        card("WAIT_LEGACY_OWNER", None, "in_progress", asks_owner=True),
    ]
    private = card("WAIT_PRIVATE", "waiting", "waiting")
    private["public_route"] = None
    cards = wanted + [private,
        card("NOT_PAUSED", "paused", "waiting"),
        card("NOT_CHECK", "check", "waiting"),
        card("NOT_RELEASE", "release", "waiting"),
        card("NOT_HANDOFF", "work", "handoff_pending"),
        card("NOT_PROBLEM", "stuck", "blocked"),
        card("NOT_LEGACY_PAUSED", None, "paused"),
        card("NOT_LEGACY_DEFERRED", None, "waiting", owner_signal="deferred"),
        card("NOT_LEGACY_PROBLEM", None, "blocked"),
    ]

    async def board(route):
        await route.fulfill(json={"items": cards, "generated_at": datetime.now(UTC).isoformat(),
                                  "done_day": {}, "done_projects": {}, "cursor": 0, "completed_count": 0})

    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "scope_board": True,
                                                       "routes": {"**/console/api/queue/board": board}})
    try:
        office = page.locator("#launcher .vo-office")
        waiting = office.locator("[data-vo-metric=wait]")
        await expect(waiting.locator("strong")).to_have_text("6")
        await expect(office.locator("[data-vo-metric=problems] strong")).to_have_text("2")
        await waiting.click()
        # Владелец видит все шесть, в том числе личную. Общая карта получает лишь её вклад в счётчик.
        await expect(office.locator(".vo-card > span")).to_have_text([item["title"] for item in [*wanted, private]])
        await expect(office.locator('[data-vo-card="WAIT_PRIVATE"]')).to_have_count(0)
        await page.evaluate("location.hash='agents-live'")
        route = browser.window(page, "team").locator(".ag-routes .or-live")
        await expect(route.locator(".or-waiting")).to_have_text("Ждут · 6")
        await route.locator(".or-waiting").click()
        await expect(route.locator(".or-list .or-subject")).to_have_text([i["title"] for i in wanted])
        assert "WAIT_PRIVATE" not in await route.inner_html()
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_shared_route_uses_privacy_mark_in_server_projection(served, chromium):
    now = datetime.now(UTC).replace(tzinfo=None)
    private = "route-private-work-fixture"
    public = "route-public-other-fixture"
    async with get_session() as db:
        for key, title, mark, project, refs, seat, at in (
            (private, "PRIVATE_ROUTE_SENTINEL", True, "vera", [{"kind": "url", "ref": "https://gitlab.itstep.org/x"}],
             "private-seat", now - timedelta(seconds=1)),
            (public, "PUBLIC_ROUTE_SENTINEL", False, "personal", [], "public-seat", now - timedelta(seconds=2)),
        ):
            card = Task(room="main", task_id=key, title=title, project=project, refs=refs,
                        status="in_progress", created_by="codex", lease_holder="codex", holder_session=seat,
                        lease_until=now + timedelta(minutes=10), last_progress_at=now)
            card.personal = mark  # an explicitly cleared/raised mark, after the project default
            db.add(card)
            db.add(Event(room="main", task_id=key, kind="handoff_accept", at=at, agent="codex", session=seat,
                         data={"from": "pm", "offer_id": key}))
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        board = await (await page.request.get(f"{served}/console/api/queue/board")).json()
        activity = await (await page.request.get(f"{served}/console/api/agents/activity")).json()
        cards = {item["task_id"]: item for item in board["items"]}
        transfers = {item["task_id"]: item for item in activity["transfers"]}
        # Owner data remains intact. The separate shared projection is fail-closed.
        assert cards[private]["area"] == "work" and cards[private]["title"] == "PRIVATE_ROUTE_SENTINEL"
        assert cards[public]["area"] == "personal" and cards[public]["title"] == "PUBLIC_ROUTE_SENTINEL"
        assert cards[private]["public_route"] is None and transfers[private]["public_route"] is None
        projected = {"room": "main", "task_id": public, "title": "PUBLIC_ROUTE_SENTINEL"}
        assert cards[public]["public_route"] == projected == transfers[public]["public_route"]
        office = page.locator("#launcher .vo-office")
        public_link = office.locator(f'[data-vo-card="{public}"]')
        await expect(public_link).to_have_attribute("aria-label", re.compile("PUBLIC_ROUTE_SENTINEL"))
        await expect(office.locator(f'[data-vo-card="{private}"]')).to_have_count(0)
        bus = office.locator(".vo-bus")
        public_transfer = bus.get_by_role("button").filter(has_text="PUBLIC_ROUTE_SENTINEL")
        await expect(public_transfer).to_have_count(1)
        projection = await office.locator(".vo-bus, .vo-card-numbers").evaluate_all(
            "nodes => nodes.map(node => node.outerHTML).join('')")
        for hidden in ("PRIVATE_ROUTE_SENTINEL", private, "private-seat"):
            assert hidden not in projection
        for link in (public_link, public_transfer):
            await link.click()
            await expect(page.locator(f"[data-card='task:main:{public}']")).to_be_visible()
            await page.locator(".inspector[open]").get_by_label("Закрыть карточку").click()
            await page.evaluate("location.hash='summary'")
            await browser.window(page, "office").wait_for(state="hidden")

        # The shared route lives on the Agents page and uses officeOpen(section, params).
        await page.evaluate("location.hash='agents-live'")
        agents = browser.window(page, "team")
        route = agents.locator(".ag-routes .or-live")
        await expect(route.locator(".or-last")).to_contain_text("PUBLIC_ROUTE_SENTINEL")
        await route.locator(".or-dev .or-title").click()
        await expect(route.locator(".or-list")).to_contain_text("PUBLIC_ROUTE_SENTINEL")
        for hidden in ("PRIVATE_ROUTE_SENTINEL", private, "private-seat"):
            assert hidden not in await route.inner_html()
        await route.locator(".or-list").get_by_text("PUBLIC_ROUTE_SENTINEL", exact=True).click()
        await expect(agents.locator(f"[data-card='task:main:{public}']")).to_be_visible()
        await page.wait_for_url(f"**/#task:main:{public}")
        await agents.locator(".inspector[open]").get_by_label("Закрыть карточку").click()
        await route.locator(".or-in").click()
        await page.wait_for_url("**/#inbox")
        await expect(browser.view(page, "inbox")).to_be_visible()

        await page.evaluate("location.hash='agents-live'")
        await route.locator(".or-release").click()
        await page.wait_for_url("**/#tasks")
        await expect(browser.view(page, "tasks").locator('[data-column="done"]')).to_be_visible()
        await page.wait_for_function("""() => {
            const board = document.querySelector('.win[data-win=office] [data-view=tasks] .board');
            const done = board?.querySelector('[data-column=done] .kcol-head');
            const viewport = board?.closest('.content');
            if (!done || !viewport) return false;
            const b = viewport.getBoundingClientRect(), d = done.getBoundingClientRect();
            return d.top >= b.top - 2 && d.bottom <= b.bottom + 2;
        }""")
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
            const projection=i=>({room:i.room,task_id:i.task_id,title:i.title||i.task_id});
            for (const item of items) {
              item.public_route=projection(item);
              if (sessionless) item.holder={agent:'codex',reference:item.task_id};
            }
            route.update({board:{items},activity:{transfers:transfers.map(e=>({...e,public_route:projection(e)}))},nameOf:a=>a.agent});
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
