"""Почта студии в Chromium. Координаты берём с реальных элементов во время движения."""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest
import pytest_asyncio
import test_console_browser as browser
from dashboard.console import pages

chromium = browser.chromium
pytestmark = pytest.mark.asyncio
STAGE = """
<link rel="stylesheet" href="/css/virtual-office-courier.css">
<style>
main { position:relative; width:640px; height:540px; margin:33px; }
section { display:grid; grid-template-columns:repeat(2,280px); gap:40px; padding:20px; }
article { height:140px; display:flex; align-items:center; justify-content:space-around; }
aside { width:44px; height:28px; background:#b99469; }
aside span { display:block; width:100%; height:100%; background:#f3e4c9; }
</style>
<main><section><div class="vo-hall" style="position:absolute;inset:172px 0 auto;height:16px"></div></section></main>
"""
START = """
async () => {
  const {officeCourier} = await import("/js/shell/virtual-office-courier.js");
  const scene = document.querySelector("section");
  for (const seat of ["a","b","c","d","e","f"]) {
    const desk = document.createElement("article");
    desk.dataset.seat = seat;
    for (const kind of ["in","work","out"]) {
      const tray = document.createElement("aside");
      tray.dataset.tray = kind;
      const item = document.createElement("span");
      item.dataset.folder = "47";
      tray.append(item);
      desk.append(tray);
    }
    scene.append(desk);
  }
  window.log = [];
  window.poses = [];
  window.visible = true;
  window.mail = officeCourier(scene, {shown:()=>visible, news:v=>log.push(v), onPose:(...v)=>poses.push(v)});
  scene.parentNode.append(mail.layer);
  window.now = Date.now();
  window.send = (events) => mail.update(events, now);
  window.offer = {kind:"offered", active:true, at:new Date(now).toISOString(), id:"1", offer_id:"offer",
    room:"room", task_id:"no-public-id", task_number:47, from:"a", to:"d", title:"no-public-title"};
  window.take = {...offer, kind:"accepted", id:"2", active:false};
  window.folder = () => document.querySelector(".vo-mail-folder");
  window.run = () => folder().getAnimations()[0];
  window.seek = n => {
    const anim = run();
    anim.pause();
    anim.currentTime = n * anim.effect.getTiming().duration;
    const box = folder().getBoundingClientRect();
    return [box.left+box.width/2, box.top+box.height/2];
  };
  window.finish = () => { run().play(); run().finish(); };
}
"""


@pytest_asyncio.fixture
async def studio(chromium):
    async def local(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            return await route.fulfill(body=STAGE, content_type="text/html")
        file = pages.STATIC_DIR / path.lstrip("/")
        return await route.fulfill(path=file, content_type="text/javascript" if path.endswith(".js") else "text/css")

    page = await chromium.new_page()
    await page.route("**/*", local)
    await page.goto("http://studio.test/")
    await page.evaluate(START)
    return page


async def center(studio, seat, tray):
    box = await studio.locator(f'[data-seat="{seat}"] [data-tray="{tray}"]').bounding_box()
    return pytest.approx([box["x"] + box["width"]/2, box["y"] + box["height"]/2], abs=0.2)


async def test_courier_stops_at_inbox_until_acceptance(studio):
    await studio.evaluate("send([]); send([offer]); seek(0)")
    assert await studio.evaluate("seek(0)") == await center(studio, "a", "out")
    assert await studio.evaluate("folder().textContent") == "№47"
    assert await studio.evaluate("poses") == [["a", "out"]]
    assert await studio.locator("[data-courier-held]").count() == 2
    # Рельс пересекает пустой зал поперёк, не идёт вдоль надписи о свободных местах.
    assert await studio.evaluate("""() => {
      const rail=document.querySelector(".vo-mail-track path");
      const points=Array.from({length:Math.floor(rail.getTotalLength())},(_,i)=>rail.getPointAtLength(i));
      const xs=points.filter(p=>Math.abs(p.y-180)<2).map(p=>p.x);
      return xs.length>0 && Math.max(...xs)-Math.min(...xs)<8;
    }""")
    assert await studio.evaluate("seek(.5)") != await center(studio, "d", "in")
    assert await studio.evaluate("seek(1)") == await center(studio, "d", "in")
    await studio.evaluate("finish()")
    await studio.wait_for_function("!folder()")
    await studio.evaluate("send([offer,{...offer,id:'echo'}])")
    assert await studio.evaluate("poses") == [["a", "out"], ["d", "in"]]
    assert await studio.locator("[data-courier-held]").count() == 0
    await studio.evaluate("send([take,offer]); seek(0)")
    assert await studio.evaluate("seek(0)") == await center(studio, "d", "in")
    assert await studio.evaluate("seek(1)") == await center(studio, "d", "work")
    await studio.evaluate("finish()")
    await studio.wait_for_function("!folder()")
    assert await studio.evaluate("poses.at(-1)") == ["d", "work"]
    assert await studio.evaluate("log") == ["Задание №47 ожидает приёма", "Задание №47 принято"]


async def test_courier_pair_in_one_snapshot(studio):
    await studio.evaluate("send([]); send([take,{...offer,active:false}]); seek(0)")
    assert await studio.evaluate("seek(0)") == await center(studio, "a", "out")
    assert await studio.locator(".vo-mail-folder").count() == 1
    assert await studio.locator("[data-courier-held]").count() == 3
    await studio.evaluate("finish()")
    await studio.wait_for_function("folder() && run().effect.getTiming().duration < 1000")
    assert await studio.evaluate("seek(0)") == await center(studio, "d", "in")
    await studio.evaluate("finish()")
    await studio.wait_for_function("!folder()")
    assert await studio.evaluate("poses") == [["a", "out"], ["d", "in"], ["d", "work"]]
    assert await studio.evaluate("log") == ["Задание №47 принято"]


async def test_courier_removes_revoked_number_and_skips_non_routes(studio):
    await studio.evaluate("send([]); send([offer]); seek(.4); send([{...offer, task_number:null}])")
    assert await studio.locator(".vo-mail-packet").count() == 0
    assert await studio.locator("[data-courier-held]").count() == 0
    await studio.evaluate("send([{...offer,to:'absent',id:2},{...offer,kind:'done',id:3}])")
    assert await studio.locator(".vo-mail-packet").count() == 0
    assert await studio.evaluate("poses") == [["a","out"]]
    assert await studio.evaluate("log.at(-1)") == "Задание №47 завершено"


async def test_courier_snapshot_visibility_and_reduced_motion(studio):
    await studio.evaluate("send([offer]); send([offer]); send([{...take, at:new Date(now-95000).toISOString()}])")
    assert await studio.evaluate("log") == []
    await studio.evaluate("visible=false; send([take]); visible=true; send([take])")
    assert await studio.evaluate("log") == []
    await studio.emulate_media(reduced_motion="reduce")
    await studio.evaluate("send([take]); send([{...offer, task_number:null}])")
    assert await studio.evaluate("log") == ["Задание ожидает приёма"]
    assert await studio.evaluate("poses") == []
    assert await studio.locator(".vo-mail-packet").count() == 0


async def test_courier_limits_concurrency_and_cancels_on_resize(studio):
    await studio.evaluate("""send([]); send([offer,
      {...offer,id:'2',offer_id:2,task_id:'b',from:'b',to:'c'},
      {...offer,id:'3',offer_id:3,task_id:'e',from:'e',to:'f'}]); seek(.2)""")
    assert await studio.locator(".vo-mail-packet").count() == 3
    await studio.evaluate("document.querySelector('main').style.width='600px'")
    await studio.wait_for_function("!folder()")
    assert await studio.locator("[data-courier-held]").count() == 0
    assert await studio.evaluate("poses") == [["a", "out"], ["b", "out"], ["e", "out"]]
    await studio.evaluate("mail.destroy(); send([]); send([offer])")
    assert await studio.locator(".vo-courier").count() == 0


async def test_office_motion_does_not_repeat_public_mail(studio):
    result = await studio.evaluate("""async () => {
      const {officeMotion} = await import("/js/shell/virtual-office-motion.js");
      const {officeDesks} = await import("/js/shell/virtual-office-desks.js");
      const {moveTracker,talkTracker} = await import("/js/shell/virtual-office-model.js");
      const floor = document.querySelector("section"), source = {agent:"pm"}, target = {agent:"finance"};
      floor.querySelector("[data-seat=a]").dataset.seat = "pm";
      floor.querySelector("[data-seat=d]").dataset.seat = "finance";
      const task = {room:"main", task_id:"card", title:"Смета"};
      const row = {...task, public_route:task, state:"in_progress", holder:source, task_number:47};
      const board = {items:[row]}, activity = {items:[]}, sheets = [];
      const state = {safeData:k=>({board,activity})[k],sourceState:()=>"fresh",nameOf:a=>a.agent,people:[]};
      const motion = officeMotion(state,{floor,news:{},air:{play:steps=>sheets.push(...steps.map(s=>s.text))},
        moved:moveTracker(),talked:talkTracker()});
      const draw = () => {
        const {events} = officeDesks({board,activity,people:[]},now);
        motion.animate(now,events);
        send(events);
      };
      draw();
      const e = {...offer,...task,public_route:task,source,target,kind:"handoff_offer",label:"Передача"};
      activity.items.push(e);
      draw();
      const first = [folder().textContent,sheets.length];
      finish();
      await new Promise(requestAnimationFrame);
      activity.items.unshift({...e,id:"take",kind:"handoff_accept",active:false});
      e.active = false;
      row.holder = target;
      draw();
      const second = [folder().textContent,sheets.length];
      activity.items = [{...e,id:"question",kind:"question",label:"Вопрос"}];
      board.items.push({...row,room:"other",title:"Второе дело"});
      draw();
      return {first,second,sheets};
    }""")
    assert result == {"first": ["№47", 0], "second": ["№47", 0], "sheets": ["Второе дело", "Вопрос"]}


@pytest.mark.parametrize("width", [375, 768, 1280, 1440])
async def test_opposing_ports_take_shortest_route_after_responsive_layout(studio, width):
    await studio.set_viewport_size({"width": width, "height": 900})
    await studio.evaluate("""() => {
      document.querySelector('main').style.width = (innerWidth - 66) + 'px';
      document.querySelector('section').style.gridTemplateColumns = 'repeat(2,minmax(0,1fr))';
      send([]);
      send([{...offer,to:'b'}]);
      seek(.2);
    }""")
    result = await studio.evaluate("""() => {
      const rail=document.querySelector('.vo-mail-track path');
      const a=document.querySelector('[data-seat=a] [data-tray=out]').getBoundingClientRect();
      const b=document.querySelector('[data-seat=b] [data-tray=in]').getBoundingClientRect();
      return {length:rail.getTotalLength(),direct:Math.abs((b.left+b.right-a.left-a.right)/2)};
    }""")
    assert result["length"] == pytest.approx(result["direct"], abs=0.2)
    assert await studio.evaluate("seek(1)") == await center(studio, "b", "in")
    await studio.evaluate("finish()")
    await studio.wait_for_function("!folder()")
    await studio.evaluate("send([{...offer,id:'back',offer_id:'back',from:'b',to:'a'}]); seek(.2)")
    assert await studio.evaluate("seek(1)") == await center(studio, "a", "in")


async def test_four_independent_packets_and_fifth_waits_for_a_free_port(studio):
    await studio.evaluate("""() => {
      const scene=document.querySelector('section');
      for(const seat of ['g','h','i','j']) {
        const desk=scene.querySelector('article').cloneNode(true);
        desk.dataset.seat=seat;scene.append(desk);
      }
      document.querySelector('main').style.height='1000px';
      window.batch=Array.from({length:5},(_,i)=>({...offer,id:'D-'+i,offer_id:'D-'+i,
        task_id:'D-'+i,from:'acegi'[i],to:'bdfhj'[i]}));
      send([]);send(batch);
      for(const folder of document.querySelectorAll('.vo-mail-folder'))folder.getAnimations()[0].pause();
    }""")
    assert await studio.locator(".vo-mail-packet").count() == 4
    assert await studio.evaluate("poses") == [[seat, "out"] for seat in "aceg"]
    await studio.evaluate("send(batch)")
    assert await studio.locator(".vo-mail-packet").count() == 4
    await studio.evaluate("finish()")
    await studio.wait_for_function("poses.some(([seat,action])=>seat==='i' && action==='out')")
    assert await studio.locator(".vo-mail-packet").count() == 4
    assert await studio.evaluate("poses.slice(-2)") == [["b", "in"], ["i", "out"]]
    await studio.evaluate("mail.destroy()")
    assert await studio.locator("[data-courier-held]").count() == 0
