"""Сцена virtual-office.js и каталог агентов: журнал, маршруты и приватность."""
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
async def test_office_feed_and_agent_directory(served, chromium, width):
    journal_reads = []

    async def journal(route):
        journal_reads.append(route.request.url)
        await route.fulfill(json={"generated_at": datetime.now(UTC).isoformat(), "items": [{
            "id": "D-transfer", "room": "main", "task_id": "FIXTURE-SAME",
            "title": "WORK_ROW_SENTINEL", "kind": "handoff_accept", "label": "Передача подтверждена",
            "agent": "codex", "at": datetime.now(UTC).isoformat(),
        }]})

    page, errors = await _open(chromium, served, width, {
        "inbox_error": False, "undecided": 14, "pending_undecided": 3, "waiting_decision": 11, "scope_board": True,
        "new_event": {"id": "w", "task_id": "FIXTURE-SAME", "title": "WORK_ROW_SENTINEL"},
        "routes": {"**/console/api/activity": journal},
    })
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".or-live")).to_have_count(0)
        await expect(office).to_have_count(1)
        entry = office.locator("[data-vo-station=in]")
        await expect(entry.locator(".vo-plaque strong")).to_have_text("3")
        await expect(entry).to_contain_text("Ждут решения: 11")
        await expect(office.locator(".vo-hall h3 strong")).to_have_text("2")
        await expect(office.locator("[data-vo-station=finance]")).to_be_visible()
        await expect(office.locator(".vo-bus, .vo-feed")).to_have_count(0)
        assert journal_reads == []
        events = office.locator("[data-vo-control=events]")
        await events.click()
        panel = office.locator("#vo-dept-detail")
        await expect(panel.locator("h4")).to_have_text("События задач")
        event = panel.locator(".vo-card", has_text="WORK_ROW_SENTINEL")
        await expect(event).to_have_count(1)
        await expect(event).to_contain_text("Передача подтверждена")
        assert len(journal_reads) == 1
        await event.click()
        await page.wait_for_url("**/#task:main:FIXTURE-SAME")
        await expect(page.locator("[data-card='task:main:FIXTURE-SAME']")).to_be_visible()
        await page.locator(".inspector[open]").get_by_label("Закрыть карточку").click()
        await page.evaluate("location.hash='summary'")
        await browser.window(page, "office").wait_for(state="hidden")
        await office.locator("[data-vo-control=department-close]").click()
        await expect(events).to_be_focused()
        # Одинаковый номер в двух комнатах не даёт доступа ко второй карточке.
        shared = office.locator('[data-vo-card="FIXTURE-SAME"]')
        await expect(shared).to_have_count(1)
        await expect(shared).to_have_attribute("title", re.compile(r"^main .*WORK_ROW_SENTINEL"))
        await expect(office.locator("[data-place=finance] [data-vo-card]")).to_have_count(0)
        await expect(office.locator('[data-vo-card="FIXTURE-DUET"]')).to_have_count(0)
        await office.locator(".vo-desks li", has=page.locator(
            '[data-vo-card="FIXTURE-SAME"]',
        )).locator(".vo-person").click()
        await expect(office.locator("#vo-dept-detail .vo-card")).to_contain_text("WORK_ROW_SENTINEL")
        await office.locator("[data-vo-control=department-close]").click()
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"office-route-{width}-launcher")

        await expect(office.locator("[data-vo-station=finance] .vo-plaque strong")).to_have_text("0")
        shared_html = await office.locator(".vo-card-numbers").evaluate_all(
            "nodes => nodes.map(node => node.outerHTML).join('')")
        assert "PERSONAL_ROW_SENTINEL" not in shared_html and "other-fixture" not in shared_html
        await page.evaluate("location.hash='agents-live'")
        agents = browser.window(page, "team")
        directory = agents.locator(".ag-directory")
        await expect(directory).to_be_visible()
        await expect(agents.locator(".ag-routes, .am-orbit")).to_have_count(0)
        await directory.locator(".ag-found[data-role=developer]").click()
        await expect(agents.locator(".am-panel .am-selection")).to_be_visible()
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"agents-directory-{width}")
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
async def test_route_module_keeps_private_cards_anonymous(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        details = await page.evaluate("""async () => {
            const {officeRoute} = await import('./static/js/shell/office-route.js');
            const route = officeRoute({jump:()=>{},task:()=>{}});
            const shared = {room:"main",task_id:"same",title:"Публичная задача"};
            const work = {...shared,public_route:shared,holder:{agent:"office_executor",session:"desk"}};
            const privateRow = {...work,room:"other",title:"Скрытая задача",public_route:null,holder:{agent:"finance"}};
            route.update({board:{items:[work,privateRow]}});
            const open = selector => {
                route.root.querySelector(selector).click();
                return route.root.querySelector(".or-list").textContent;
            };
            const team = open(".or-dev .or-title");
            const finance = open(".or-finance");
            const count = route.root.querySelector(".or-finance .or-title strong").textContent;
            const markup = route.root.outerHTML;
            route.root.querySelector(".or-list > div > button:last-child").click();
            const employee = open(".or-worker0");
            const outgoing = open(".or-send");
            return {team, finance, count, markup, employee, outgoing};
        }""")
        assert "Публичная задача" in details["team"] and "Публичная задача" in details["employee"]
        assert details["count"] == "1"
        assert "Нет открытых карточек для общей карты" in details["finance"]
        assert "Скрытая задача" not in details["markup"] and "other" not in details["markup"]
        assert "нет назначенных исходящих" in details["outgoing"]
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_waiting_count_includes_hidden_card_but_public_list_does_not(served, chromium):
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
        await expect(office.locator(".or-live")).to_have_count(0)
        waiting = office.locator("[data-vo-metric=wait]")
        await expect(waiting.locator("strong")).to_have_text("6")
        await expect(office.locator("[data-vo-metric=problems] strong")).to_have_text("2")
        await waiting.click()
        # Владелец видит все шесть, в том числе личную. Общая карта получает лишь её вклад в счётчик.
        await expect(office.locator(".vo-card > span")).to_have_text([item["title"] for item in [*wanted, private]])
        await expect(office.locator('[data-vo-card="WAIT_PRIVATE"]')).to_have_count(0)
        await expect(office.locator(".vo-bus, .vo-feed")).to_have_count(0)
        projection = await office.locator(".vo-card-numbers").evaluate_all(
            "nodes => nodes.map(node => node.outerHTML).join('')")
        assert "WAIT_PRIVATE" not in projection
        # Изолированная проверка модуля общих маршрутов и его публичной проекции.
        public_list = await page.evaluate("""async items => {
            const {officeRoute} = await import('./static/js/shell/office-route.js');
            const route = officeRoute({jump:()=>{},task:()=>{}});
            route.update({board:{items}});
            const waiting = route.root.querySelector('.or-waiting');
            waiting.click();
            return [waiting.textContent,
                [...route.root.querySelectorAll('.or-list .or-subject')].map(n=>n.textContent), route.root.innerHTML];
        }""", cards)
        assert public_list[:2] == ["Ждут · 6", [i["title"] for i in wanted]]
        assert "WAIT_PRIVATE" not in public_list[2]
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
        await expect(office.locator(".or-live")).to_have_count(0)
        public_link = office.locator(f'[data-vo-card="{public}"]')
        await expect(public_link).to_have_attribute("aria-label", re.compile("PUBLIC_ROUTE_SENTINEL"))
        await expect(office.locator(f'[data-vo-card="{private}"]')).to_have_count(0)
        await expect(office.locator(".vo-bus, .vo-feed")).to_have_count(0)
        projection = await office.locator(".vo-card-numbers").evaluate_all(
            "nodes => nodes.map(node => node.outerHTML).join('')")
        for hidden in ("PRIVATE_ROUTE_SENTINEL", private, "private-seat"):
            assert hidden not in projection
        await public_link.click()
        await page.wait_for_url(f"**/#task:main:{public}")
        await expect(page.locator(f"[data-card='task:main:{public}']")).to_be_visible()
        await page.locator(".inspector[open]").get_by_label("Закрыть карточку").click()
        await page.evaluate("location.hash='summary'")
        await browser.window(page, "office").wait_for(state="hidden")

        await page.evaluate("location.hash='agents-live'")
        agents = browser.window(page, "team")
        await agents.locator(".ag-found[data-kind=coordinator]").click()
        await agents.locator(".am-panel").get_by_role("button", name="Входящие Офиса").click()
        await page.wait_for_url("**/#inbox")
        await expect(browser.view(page, "inbox")).to_be_visible()

        await page.evaluate("location.hash='summary'")
        await office.locator("[data-vo-station=release]").click()
        await office.locator("[data-vo-dept-window=release]").click()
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
