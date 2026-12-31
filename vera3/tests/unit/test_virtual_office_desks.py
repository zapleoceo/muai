"""Проверка модели рабочих мест в Chromium. Время и ответы источников фиксированы."""
from __future__ import annotations

import pytest
import pytest_asyncio
import test_console_browser as browser
from dashboard.console import pages, session
from vera_shared.llm.employee_roles import ROLES

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def desks(served, chromium):
    page = await chromium.new_page()
    try:
        await page.context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": browser.console_token(), "url": served}])
        base = f"{served}/console/static/{pages.STATIC_VERSION}/js/"
        await page.goto(base + "format.js")
        await page.evaluate("""async ({url,roles}) => {
          const {officeDesks, deskTracker} = await import(url);
          const now=Date.parse("2026-12-31T06:00:00Z"), iso=s=>new Date(now+s*1000).toISOString();
          const run={id:"job:1",role:"secretary",agent:"draft",status:"running",created_at:iso(-10),
            started_at:iso(-5),editor:true,action:"Подготовка текста"};
          const runtime={available:true,complete:true,roles,jobs:[run]};
          const data={activity:{runtime},board:{items:[]},overview:{registrations:[]},people:[]};
          Object.assign(window,{officeDesks, deskTracker, now, iso, run, runtime, data});
        }""", {"url": base + "shell/virtual-office-desks.js",
                "roles": [{"id": key, "name": name, "tracked": key != "developer"}
                          for key, (name, _) in ROLES.items() if key != "otk"]})
        yield page.evaluate
    finally:
        await page.context.close()


async def test_roles_are_separate_and_one_call_with_style_is_one_job(desks):
    snapshot = await desks("""() => {
      runtime.jobs.push(run, {id:"job:2", role:"translator", status:"pending", created_at:iso(-5), action:"Перевод"});
      const {roles,runs}=officeDesks(data,now);
      return {roles:Object.fromEntries(roles.map(r=>[r.id,r])),runs};
    }""")
    roles = snapshot["roles"]
    assert set(roles) == set(ROLES) - {"otk"}
    assert roles["editor"]["running"][0]["embedded"] is True
    assert "Подготовка текста" in roles["editor"]["action"]
    assert roles["secretary"]["state"] == roles["editor"]["state"] == "work"
    assert roles["translator"]["state"] == "waiting" and not roles["translator"]["sleeping"]
    assert roles["analyst"]["sleeping"] and not roles["developer"]["sleeping"]
    run, = snapshot["runs"]
    assert run["seats"] == ["role:secretary", "role:editor"] and "task_id" not in run


async def test_stale_or_partial_source_never_means_sleep(desks):
    results = await desks("""() => {
      const editor=()=>officeDesks(data,now).roles.find(r=>r.id==="editor");
      runtime.jobs=[{...run,role:"editor",agent:"outgoing-editor",editor:false}];
      const direct=editor();
      runtime.jobs=[]; runtime.complete=false;
      const partial=editor();
      runtime.complete=true;runtime.available=false;
      const unavailable=editor();
      runtime.available=true;data.activity.generated_at=iso(-180);
      const stale=editor();
      data.activity.generated_at=iso(0);
      runtime.jobs=[{...run,status:"error",completed_at:null}];
      return [direct,partial,unavailable,stale,editor(),officeDesks(data,now).runs];
    }""")
    direct, partial, unavailable, stale, failed, runs = results
    assert not direct["running"][0]["embedded"]
    assert all(r["state"] == "unknown" and not r["sleeping"] for r in (partial, unavailable, stale))
    assert failed["last"]["status"] == "error" and failed["last"]["at"] is None and not runs


async def test_only_confirmed_mail_is_in_the_tray_and_board_proves_the_holder(desks):
    offered, accepted, done, inactive = await desks("""() => {
      const card={room:"main",task_id:"task",title:"Проверка"};
      const source={agent:"dispatcher"}, target={agent:"dot",session:"s"};
      const offer={...card,public_route:card,id:"event:7",at:iso(-10),kind:"offer_sent",offer_id:"p",
        source,target:{agent:"dot"},active:true};
      data.activity.items=[offer];data.activity.handoffs=[offer];
      data.board.items=[{...card,public_route:card,task_number:42}];
      const snapshot=()=>{
        const {events,trays}=officeDesks(data,now);
        return {events,trays:Object.fromEntries(trays)};
      };
      const offered=snapshot();
      offer.active=false;
      const inactive=snapshot();
      data.activity.items.unshift({...offer,id:"event:8",kind:"offer_accepted",target,at:iso(-5)});
      data.board.items[0].holder=target;
      data.board.items.push({...card,room:"other",title:"PRIVATE",holder:target,task_number:99});
      data.activity.items.push({...offer,id:"private",room:"other",title:"PRIVATE",public_route:null});
      const accepted=snapshot();
      data.board.items=[];
      data.activity.items.unshift({...offer,id:"event:9",kind:"done",source:target,target:null,at:iso(-2)});
      return [offered,accepted,snapshot(),inactive];
    }""")
    common, personal = 'person:["dot",null]', 'person:["dot","s"]'
    assert len(offered["events"]) == 1
    assert offered["trays"][common]["inbox"] == offered["trays"]["dispatch"]["outbox"]
    assert not inactive["trays"] and personal not in offered["trays"]
    opened, hidden = accepted["trays"][personal]["opened"]
    assert opened["task_number"] == 42 and opened["offer_id"] == "p" and hidden == {}
    assert "PRIVATE" not in str(accepted) and common not in accepted["trays"]
    assert accepted["events"][0]["kind"] == "accepted" and accepted["events"][0]["to"] == personal
    assert done["events"][0]["kind"] == "done" and done["events"][0]["to"] == "release"
    assert done["trays"] == {}


async def test_no_replay_on_first_open_reset_or_source_recovery(desks):
    steps = await desks("""() => {
      const tracker=deskTracker();
      const next=t=>tracker.next(officeDesks(data,now+t*1000),now+t*1000);
      const result=[next(0)];
      runtime.jobs=[{...run,id:"job:2",started_at:iso(1)}];
      data.people=[{id:"one",actor:{agent:"dot",session:"s"},alive:true,state:"free",presence:"free",cards:[]}];
      result.push(next(2),next(3));
      runtime.jobs=[{...runtime.jobs[0],status:"done",completed_at:iso(4)}];
      result.push(next(5)); tracker.reset();
      result.push(next(6));
      runtime.available=false;data.overview=null;
      result.push(next(7));
      runtime.available=true;data.overview={registrations:[]};
      runtime.jobs=[{...run,id:"job:3",started_at:iso(7)}];
      result.push(next(8));
      runtime.jobs=[{...run,id:"old",started_at:iso(-30)}];
      result.push(next(9));
      return result;
    }""")
    assert steps[1]["runs"][0]["kind"] == "started" and steps[1]["arrivals"][0]["sleeping"]
    assert steps[3]["runs"][0]["kind"] == "done"
    for index in (0, 2, 4, 5, 6, 7):
        assert steps[index] == {"runs": [], "arrivals": []}


async def test_visible_board_wins_over_an_older_public_event_and_unknown_is_not_idle(desks):
    result = await desks("""() => {
      const actor={agent:"dot",session:"s"}, card={room:"main",task_id:"task",title:"OLD_TITLE"};
      data.board.items=[{...card,public_route:null,task_number:51,holder:actor}];
      data.activity.items=[{...card,public_route:card,id:"event:9",at:iso(-3),kind:"handoff_accept",
        source:{agent:"pm"},target:actor,offer_id:"offer"}];
      data.people=[{id:"one",actor,alive:true,presence:"unknown",state:"free",cards:[]}];
      const {sessions,trays,events}=officeDesks(data,now);
      return {sessions,trays:[...trays.values()],events};
    }""")
    assert result["events"] == [] and result["trays"][0]["opened"] == [{}]
    person, = result["sessions"]
    assert person["state"] == "unknown" and not person["sleeping"]
