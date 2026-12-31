"""Сводка выбирает только записи участника и не загружает дополнительную статистику."""
from __future__ import annotations

import pytest
import pytest_asyncio
import test_console_browser as browser
from dashboard.console import pages, session

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def facts(served, chromium):
    page = await chromium.new_page(viewport={"width": 375, "height": 720})
    try:
        base = f"{served}/console/static/{pages.STATIC_VERSION}/"
        await page.context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": browser.console_token(), "url": served}])
        await page.goto(base + "js/format.js")
        await page.add_style_tag(url=base + "css/agent-facts.css")
        await page.evaluate("""async url => {
          const {agentFacts}=await import(url);
          const now=Date.now(), at=m=>new Date(now-m*60000).toISOString();
          const data={freshRoom:true,officeAt:at(0),freshActivity:{generated_at:at(0)}};
          const opened=[], draw=actor=>{
            const root=agentFacts(actor,data,key=>opened.push(key));
            document.body.replaceChildren(root);
            return {
              labels:[...root.querySelectorAll("dt")].map(n=>n.textContent),
              values:[...root.querySelectorAll("dd")].map(n=>n.textContent),
              bars:root.querySelectorAll(".af-plot i").length,
              text:root.textContent, width:root.scrollWidth, room:root.clientWidth,
            };
          };
          Object.assign(window,{draw,at,data,opened});
        }""", base + "js/views/agent-facts.js")
        yield page
    finally:
        await page.context.close()


async def test_role_uses_direct_receipts_and_live_shared_editor_only_once(facts):
    attempted = []
    facts.on("request", lambda req: attempted.append(req.url))
    summary, partial, failed = await facts.evaluate("""() => {
      const actor={id:"x",role:{id:"editor"}};
      const job={id:"job:1",role:"pm",editor:true,status:"running",started_at:at(1),action:"Вопрос <img src=x>"};
      data.freshActivity.runtime={available:true,complete:true,jobs:[job,job],
        roles:[{id:"editor",name:"Редактор",tracked:true},{id:"pm",name:"PM",tracked:true}]};
      data.roleActivity=[{role:"pm",activity:[{kind:"done",at:at(2)}]},
        {role:"editor",activity:[{kind:"done",at:at(6)},{kind:"error",at:at(3)},
          {kind:"done",at:at(62)},{kind:"error",at:at(-5)}]}];
      const summary=draw(actor);
      data.freshActivity.runtime.complete=false;
      const partial=draw(actor);
      data.freshRoom=false;data.freshActivity=null;
      return [summary,partial,draw(actor)];
    }""")
    assert summary["values"] == ["1", "0"] and summary["bars"] == 2
    assert "Ответов 1 · ошибок 1" in summary["text"] and "Вопрос <img src=x>" in summary["text"]
    assert summary["width"] <= summary["room"] + 1
    assert partial["values"] == ["≥ 1", "—"]
    assert failed["values"] == [] and failed["bars"] == 0 and "неизвестна" in failed["text"]
    await facts.get_by_role("button", name="Расходы всех агентов").click()
    assert await facts.evaluate("opened") == ["agent-usage"]
    assert not attempted


async def test_card_counts_use_the_exact_registration_and_room(facts):
    active, directory, ambiguous, stale = await facts.evaluate("""() => {
      const task={room:"a",task_id:"1"}, other={...task,room:"b"}, reserve={...task,task_id:"2"};
      const owner={registration_reference:"ref",session:"s",tasks:[task,task],reserved:[reserve],assigned:[task,reserve,other]};
      const record={reference:"ref",alive:true,passport:{account_label:"PRIVATE"},
        activity:[{kind:"done",at:at(3),title:"SENSITIVE"},{kind:"progress",at:at(4)}]};
      data.people=[owner,{...owner,registration_reference:"another",tasks:[]}];
      data.registrations=[record];
      const actor={id:"x",kind:"actor",person:{reference:"ref",actor:owner}};
      const active=draw(actor), directory=draw({id:"x",registration:record,person:owner});
      data.people.push(owner);
      const ambiguous=draw(actor);
      data.freshRoom=false;
      return [active,directory,ambiguous,draw(actor)];
    }""")
    assert active == directory and active["values"] == ["1", "1", "1"]
    assert "Действий 2 · закрытий 1" in active["text"] and active["bars"] == 1
    assert "PRIVATE" not in active["text"] and "SENSITIVE" not in active["text"]
    assert ambiguous["values"] == [] and stale["values"] == [] and stale["bars"] == 0


async def test_dispatcher_window_and_distinct_offers(facts):
    moves, dispatcher = await facts.evaluate("""() => {
      const event={offer_id:"one",kind:"handoff_offer",room:"a",task_id:"1"};
      data.freshActivity.handoffs=[event,event,{...event,kind:"handoff_accept"},{...event,room:"b"}];
      data.dispatcher={available:true,queue:0,total:12,within:11,window_h:24,target_s:30};
      return [draw({kind:"coordinator"}),draw({kind:"dispatcher"})];
    }""")
    assert moves["values"] == ["2", "1"]
    assert dispatcher["values"] == ["0", "11", "12"]
    assert "24 ч" in dispatcher["text"] and "30 с" in dispatcher["text"]
    await facts.get_by_role("button", name="Сроки обработки").click()
    assert await facts.evaluate("opened") == ["sla"]


async def test_profile_does_not_inherit_all_studio_work(facts):
    profile, missing, stale = await facts.evaluate("""() => {
      data.freshActivity.runtime={available:true,complete:true,jobs:[
        {id:"job:1",role:"analyst",agent:"staff-atlas",status:"pending"},
        {id:"job:2",role:"analyst",agent:"studio",status:"running"}]};
      const actor={profile:{agent_def_id:"staff-atlas"}};
      const current=draw(actor), missing=draw({profile:{agent_def_id:"studio"}});
      data.freshActivity.generated_at=at(10);
      return [current,missing,draw(actor)];
    }""")
    assert profile["values"] == ["0", "1"]
    assert not missing["values"]
    assert not stale["values"] and "Нет свежих данных" in stale["text"]


async def test_group_distinguishes_unknown_presence_and_shared_cards(facts):
    summary = await facts.evaluate("""() => {
      const card={room:"main",task_id:"one"};
      data.people=[{registration_reference:"a",tasks:[card]}, {registration_reference:"b",assigned:[card]}];
      const actor=(reference,presence,alive=true)=>({person:{reference,presence,alive}});
      return draw({kind:"group",children:[actor("a","working"),actor("b","free"),
        actor("c","unknown"),actor("d","working",false)]});
    }""")
    assert summary["values"] == ["1", "1", "1", "1", "0", "0"]
    assert "только для подтверждённых сессий" in summary["text"]
