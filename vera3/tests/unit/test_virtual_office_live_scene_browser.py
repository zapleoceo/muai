"""One Office plan keeps real card links, adapts the room and exposes factual states."""
from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
import test_virtual_office_browser as office_fixture
from playwright.async_api import Browser, expect

served = office_fixture.served
chromium = office_fixture.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 768, 1280, 1440])
async def test_single_plan_room_growth_links_and_visible_states(served, chromium, width):
    page, errors = await office_fixture._open(
        chromium, served, width, {"inbox_error": False, "scope_board": True},
    )
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-bus, .vo-feed")).to_have_count(0)
        await expect(office.locator("[data-vo-control=events]")).to_be_visible()
        for selector, clearance in ((".vo-scene", 20), (".vo-desks", 12), (".vo-service", 7)):
            assert await office.locator(selector).evaluate(
                "(el, clearance) => parseFloat(getComputedStyle(el).rowGap) >= clearance", clearance
            )
        await expect(office.locator(".or-live, .vo-side")).to_have_count(0)
        await expect(office.locator(".vo-sla")).to_contain_text("SLA")
        await expect(office.locator("[data-vo-card='FIXTURE-SAME']")).to_have_count(1)
        await expect(office.locator("[data-vo-card='FIXTURE-DUET']")).to_have_count(0)
        await expect(office.locator("[data-vo-station=dispatch] .vo-furniture")).to_be_visible()
        assert await office.locator(".vo-scene").evaluate(
            "el => !getComputedStyle(el).gridTemplateAreas.includes('bus')"
        )
        await expect(office.locator(".vo-hall .vo-current").first).to_be_visible()
        assert await office_fixture.browser.no_sideways_scroll(page)
        events = office.locator("[data-vo-control=events]")
        await events.click()
        await expect(office.locator("#vo-dept-detail h4")).to_have_text("События задач")
        await expect(events).to_have_attribute("aria-expanded", "true")
        await events.click()
        await expect(events).to_be_focused()
        await office.locator("[data-vo-card='FIXTURE-SAME']").click()
        await page.wait_for_url("**/#task:main:FIXTURE-SAME")

        result = await page.evaluate("""async () => {
          const {sceneView} = await import('./static/js/shell/virtual-office-scene.js');
          const {patchChildren} = await import('./static/js/patch.js');
          const host=document.createElement('section'); host.className='vo-office';
          const floor=document.createElement('div'); floor.className='vo-scene'; host.append(floor);
          document.body.replaceChildren(host);
          const stations=Object.fromEntries(['in','dispatch','pm','queue','check','release','finance','vera','watch']
            .map(id=>[id,{id,count:0,state:'free',word:'на связи'}]));
          const clicks=[], on={now:Date.now(), nameOf:()=>'', open:()=>{}, openPerson:id=>clicks.push(id),
            openTask:(room,id)=>clicks.push([room,id]),routes:[{room:'main',task_id:'REAL-42'}]};
          const card={room:'main',id:'REAL-42',title:'Проверяемая карточка',word:'В работе',stage:'work'};
          const member=n=>({id:'person-'+n,actor:{agent:'codex',session:'session-'+n},
            name:'Исполнитель '+n,model:'gpt-test',cards:n===0?[card]:[],state:'unknown',word:'неизвестно',
            known:{board:true,agents:false,overview:false},problems:[]});
          const sizes=[];
          for(const count of [0,1,4,12,2]) {
            patchChildren(floor,sceneView({stations,people:Array.from({length:count},(_,n)=>member(n)),
              known:true,loading:false,empty:null},on),true);
            await new Promise(resolve=>setTimeout(resolve,360));
            const hall=floor.querySelector('.vo-hall'), avatars=[...hall.querySelectorAll('.portrait')];
            const overflow=[...floor.querySelectorAll('button,.vo-current')].some(el=>el.scrollWidth>el.clientWidth+1);
            sizes.push({count,shown:avatars.length,height:hall.offsetHeight,width:hall.offsetWidth,overflow});
          }
          const first=floor.querySelector('.vo-person'), state=first.parentElement.querySelector('.vo-current-state');
          const right=state.getBoundingClientRect().left>=first.querySelector('.portrait').getBoundingClientRect().right-1;
          first.click(); floor.querySelector('[data-vo-card="REAL-42"]').click();
          first.dataset.state='work';
          const dot=first.querySelector('.vo-matrix-dot'), pulse=getComputedStyle(dot);
          return {sizes,right,word:state.textContent,clicks,nested:floor.querySelectorAll('button button').length,
            matrix:{maker:first.querySelector('.vo-developer').dataset.maker,
              iterations:pulse.animationIterationCount,duration:pulse.animationDuration,
              photos:first.querySelectorAll('.portrait img').length}};
        }""")
        assert all(row["shown"] == row["count"] and not row["overflow"] for row in result["sizes"])
        assert result["sizes"][3]["height"] > result["sizes"][4]["height"]
        assert result["right"] and result["word"] == "неизвестно"
        assert result["clicks"] == ["person-0", ["main", "REAL-42"]]
        assert result["nested"] == 0
        assert result["matrix"] == {"maker": "gpt", "iterations": "infinite", "duration": "1.4s", "photos": 0}
        await page.emulate_media(reduced_motion="reduce")
        assert await page.locator(".vo-matrix-dot").first.evaluate(
            "el => getComputedStyle(el).animationName"
        ) == "none"
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 768, 1280, 1440])
async def test_presence_groups_keep_focus_and_compact_idle_without_inventing_sleep(
    served: str, chromium: Browser, width: int,
) -> None:
    page, errors = await office_fixture._open(
        chromium, served, width, {"inbox_error": False, "scope_board": True},
    )
    try:
        result = await page.evaluate("""async () => {
          const {sceneView} = await import('./static/js/shell/virtual-office-scene.js');
          const {patchChildren} = await import('./static/js/patch.js');
          const host=document.createElement('section'); host.className='vo-office';
          const floor=document.createElement('div'); floor.className='vo-scene'; host.append(floor);
          document.body.replaceChildren(host);
          const stations=Object.fromEntries(['in','dispatch','pm','queue','check','release','finance','vera','watch']
            .map(id=>[id,{id,count:0,state:'free',word:'на связи'}]));
          const people=Array.from({length:3},(_,n)=>({id:'person-'+n,actor:{agent:'codex',session:'session-'+n},
            name:'Исполнитель '+n,model:'gpt-test',cards:[],state:'free',word:'свободен',
            known:{board:true,agents:true,overview:true},problems:[]}));
          const on={now:Date.now(),nameOf:()=>'',open:()=>{},openPerson:()=>{},openTask:()=>{}};
          const draw=sessions=>patchChildren(floor,sceneView({stations,people,sessions,known:true,
            loading:false,empty:null},on),true);
          const sessions=people.map((p,i)=>({id:p.id,live:i!==2,state:i===2?'unknown':'free',sleeping:i===0}));
          draw(sessions);
          const button=floor.querySelector('[data-vo-person="person-0"]');
          const sleeper=button.parentElement.getBoundingClientRect().height;
          const awake=floor.querySelector('[data-vo-person="person-1"]').parentElement.getBoundingClientRect().height;
          const compact=button.parentElement.hasAttribute('data-compact');
          const asleep=button.parentElement.dataset.presence==='sleep';
          button.focus();
          people[0].state='work';
          draw(sessions.map(s=>({...s,sleeping:false,state:'work'})));
          const preserved=document.activeElement===button && button.isConnected;
          const expanded=button.parentElement.getBoundingClientRect().height>sleeper;
          draw([]);
          return {sleeper,awake,compact,asleepInitially:asleep,preserved,expanded,
            unknown:floor.querySelectorAll('[data-presence="unknown"]').length,
            asleep:floor.querySelectorAll('[data-presence="sleep"]').length,
            overflow:document.documentElement.scrollWidth>innerWidth};
        }""")
        assert result["compact"] and result["asleepInitially"]
        assert result["sleeper"] <= 40 and result["awake"] <= 40
        assert result["preserved"] and result["expanded"]
        assert result["unknown"] == 3 and result["asleep"] == 0
        assert not result["overflow"] and not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 768, 1280, 1440])
@pytest.mark.parametrize("reduced", [False, True])
async def test_production_corridors_connect_real_trays(
    served: str, chromium: Browser, width: int, reduced: bool,
) -> None:
    page, errors = await office_fixture._open(
        chromium, served, width, {"inbox_error": False, "scope_board": True},
    )
    try:
        await page.emulate_media(reduced_motion="reduce" if reduced else "no-preference")
        await expect(page.locator("#launcher .vo-scene [data-tray=out]").first).to_be_visible()
        result = await page.evaluate("""async () => {
          const {sceneCorridor} = await import('./static/js/shell/virtual-office-routing.js');
          const scene=document.querySelector('#launcher .vo-scene');
          const {sceneBox,localRect}=await import('./static/js/shell/virtual-office-geometry.js');
          const box=sceneBox(scene);
          const seats=[...scene.querySelectorAll('[data-seat]')].filter(n=>
            n.querySelector('[data-tray=out]')?.getBoundingClientRect().width>0);
          const centre=n=>{
            const r=localRect(n,box);
            return [(r.left+r.right)/2,(r.top+r.bottom)/2];
          };
          const missing=[],lengths=[];
          for(const a of seats)for(const b of seats) {
            if(a===b)continue;
            const source=a.querySelector('[data-tray=out]'),target=b.querySelector('[data-tray=in]');
            const from=centre(source),to=centre(target);
            const path=sceneCorridor(scene,box,from,to,source,target);
            if(!path)missing.push([a.dataset.seat,b.dataset.seat]);
            else lengths.push({distance:path.distance,direct:Math.abs(from[0]-to[0])+Math.abs(from[1]-to[1])});
          }
          return {seats:seats.length,missing,lengths,
            gap:parseFloat(getComputedStyle(scene).rowGap),
            scenes:document.querySelectorAll('#launcher .vo-scene').length};
        }""")
        assert result["scenes"] == 1 and result["seats"] >= 6
        assert result["gap"] >= 20
        assert result["missing"] == []
        assert all(p["distance"] >= p["direct"] - 0.01 for p in result["lengths"])
        assert await office_fixture.browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 768, 1280, 1440])
async def test_card_timing_refresh_keeps_keyboard_focus_and_exact_action(
    served: str, chromium: Browser, width: int,
) -> None:
    page, errors = await office_fixture._open(
        chromium, served, width, {"inbox_error": False, "scope_board": True},
    )
    try:
        await page.evaluate("""async () => {
          const {cardView}=await import('./static/js/shell/virtual-office-model.js');
          const {cardNumbers}=await import('./static/js/shell/virtual-office-details.js');
          const {patchChildren}=await import('./static/js/patch.js');
          const host=document.createElement('section'); host.className='vo-office';
          host.id='timing-fixture'; document.body.replaceChildren(host);
          const item={room:'main',task_id:'D-synthetic',task_number:73,title:'Синтетическое поручение',
            board_stage:'work',state:'in_progress',held_since:'2026-12-31T12:00:00',
            forecast_at:'2027-01-01T01:00:00Z'};
          window.timingClicks=[];
          window.timingDraw=forecast=>{
            patchChildren(host,[cardNumbers([cardView({...item,forecast_at:forecast})],
              (...target)=>window.timingClicks.push(target),[{room:item.room,task_id:item.task_id}])],true);
          };
          window.timingDraw(item.forecast_at);
        }""")
        card = page.locator("#timing-fixture [data-vo-card]")
        await expect(card).to_have_accessible_name(re.compile("№73.*Синтетическое поручение.*Старт.*прогноз"))
        await card.focus()
        await page.evaluate("window.timingDraw('2027-01-01T02:00:00Z')")
        await expect(card).to_be_focused()
        await expect(card.locator("time").nth(1)).to_have_attribute("datetime", "2027-01-01T02:00:00.000Z")
        await expect(card).not_to_contain_text("Синтетическое поручение")
        assert await office_fixture.browser.no_sideways_scroll(page)
        await card.press("Enter")
        assert await page.evaluate("window.timingClicks") == [["main", "D-synthetic"]]
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 768, 1280, 1440])
async def test_zoom_scales_one_map_and_keeps_scroll_inside_widget(served, chromium, width):
    page, errors = await office_fixture._open(
        chromium, served, width, {"inbox_error": False, "scope_board": True},
    )
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-map")).to_have_count(1)
        await expect(office.locator(".vo-zoom output")).to_have_text(re.compile(r"\d+%"))
        zoom = office.get_by_role("button", name="Увеличить полотно", exact=True)
        await zoom.click()
        await zoom.click()
        await expect(office.locator(".vo-map")).to_have_count(1)
        assert await office_fixture.browser.no_sideways_scroll(page)
        assert await office.locator(".vo-extent").evaluate("""el => {
          const map=el.firstElementChild.getBoundingClientRect(), box=el.getBoundingClientRect();
          return Math.abs(map.width-box.width)<1 && Math.abs(map.height-box.height)<1;
        }""")
        await office.get_by_role("button", name="Вписать", exact=True).click()
        assert await office.locator(".vo-viewport").evaluate(
            "el => el.scrollWidth <= el.clientWidth + 1 && el.scrollLeft === 0"
        )
        await office.locator("[data-vo-card='FIXTURE-SAME']").click()
        await page.wait_for_url("**/#task:main:FIXTURE-SAME")
        assert not errors
    finally:
        await page.context.close()


def _pull(state, ci="success", release=None):
    return [{"repo": "muai", "pr": 1, "state": state, "ci": ci, "release": release, "sync": "fresh"}]


@pytest.mark.parametrize("width", [375, 768, 1280, 1440])
async def test_seventeen_zones_share_one_canvas(served, chromium, width):
    now = datetime.now(UTC).isoformat()

    def card(number, stage, holder=None, **extra):
        key = f"D-{number}"
        return {"room": "main", "task_id": key, "task_number": number, "title": key, "area": "work", "state": "in_progress",
                "board_stage": stage, "public_route": {"room": "main", "task_id": key, "title": key}, "created_at": now,
                "priority": 2, "asks_owner": False,
                "holder": holder and {"agent": holder, "session": "fixture", "lease_until": now}, **extra}

    items = [
        card(1, "work", "codex"), card(2, "new"), card(3, "check"), card(4, "check", revisions=_pull("open", "running")),
        card(5, "release", revisions=_pull("open")), card(6, "release", revisions=_pull("merged", release="running")),
        card(7, "me"), card(8, "waiting"), card(9, "work", "sender"),
    ]

    async def board(route):
        await route.fulfill(json={"generated_at": now, "items": items, "cursor": 0, "completed_count": 4,
                                  "done_day": {"all": 4}, "done_projects": {}})

    page, errors = await office_fixture._open(
        chromium, served, width, {"inbox_error": False, "routes": {"**/console/api/queue/board": board}},
    )
    try:
        office = page.locator("#launcher .vo-office")
        for zone, number in (("queue", 1), ("check", 1), ("ci", 1), ("release", 1), ("deploy", 1), ("done", 4),
                             ("ask", 1), ("hold", 1), ("out", 1), ("offer", 0)):
            await expect(office.locator(f"[data-vo-station={zone}] strong")).to_have_text(str(number))
        await expect(office.locator("[data-vo-station=full]")).to_contain_text("нет данных")
        await expect(office.locator(".vo-lanes path").first).to_be_attached()
        layout = await office.locator(".vo-scene").evaluate("""scene => {
          const zones=[...scene.querySelectorAll('[data-zone]')], floor=scene.getBoundingClientRect();
          const boxes=zones.map(z=>z.getBoundingClientRect());
          return {ids:zones.map(z=>z.dataset.zone), owners:zones.every(z=>z.querySelector('.vo-owner')?.textContent),
            inside:boxes.every(b=>b.left>=floor.left-1&&b.right<=floor.right+1&&b.top>=floor.top-1&&b.bottom<=floor.bottom+1),
            overlap:boxes.some((a,i)=>boxes.some((b,j)=>j>i&&a.left<b.right-1&&b.left<a.right-1&&a.top<b.bottom-1&&b.top<a.bottom-1)),
            ports:[...new Set([...scene.parentElement.querySelectorAll('.vo-lanes [data-port]')].map(n=>n.dataset.port))],
            rails:[...scene.parentElement.querySelectorAll('.vo-lanes [data-rail]')].length};
        }""")
        assert sorted(layout["ids"]) == sorted([
            "in", "dispatch", "pm", "queue", "offer", "dev", "check", "ci", "release", "deploy", "done",
            "ask", "hold", "watch", "special", "full", "out"])
        assert layout["owners"] and layout["inside"] and not layout["overlap"]
        assert sorted(layout["ports"]) == sorted(layout["ids"])
        assert layout["rails"] >= 1
        assert await office_fixture.browser.no_sideways_scroll(page)

        # Check the precise four demo endpoint paths before animation, to distinguish
        # a blocked route from a geometry refresh cancelling already-started motion.
        routes = await office.locator(".vo-scene").evaluate("""async scene => {
          const {sceneBox,localRect}=await import('./static/js/shell/virtual-office-geometry.js');
          const {sceneCorridor}=await import('./static/js/shell/virtual-office-routing.js');
          const box=sceneBox(scene),node=id=>scene.querySelector('[data-vo-station='+id+']');
          const centre=n=>{const r=localRect(n,box);return [r.left+r.width/2,r.top+Math.min(r.height/2,50)]};
          return [['pm','finance'],['queue','check'],['ci','deploy'],['check','queue']].map(([a,b])=>
            [a,b,Boolean(sceneCorridor(scene,box,centre(node(a)),centre(node(b)),node(a),node(b)))]);
        }""")
        assert all(path[2] for path in routes), routes
        # Демо ничего не читает и не пишет: четыре вымышленных номера, один возврат.
        requests = []
        page.on("request", lambda request: requests.append(request.method) if request.method != "GET" else None)
        await office.locator("[data-vo-control=demo]").click()
        await expect(office.locator(".vo-sheet[data-demo]")).to_have_count(4)
        await expect(office.locator(".vo-sheet[data-back]")).to_have_text("D-104")
        await expect(office.locator(".vo-sheet")).to_have_count(0)
        assert not requests and not errors
    finally:
        await page.context.close()
