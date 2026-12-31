"""One Office plan keeps real card links, adapts the room and exposes factual states."""
from __future__ import annotations

import pytest
import test_virtual_office_browser as office_fixture
from playwright.async_api import expect

served = office_fixture.served
chromium = office_fixture.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 768, 1280])
async def test_single_plan_room_growth_links_and_visible_states(served, chromium, width):
    page, errors = await office_fixture._open(
        chromium, served, width, {"inbox_error": False, "scope_board": True},
    )
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-scene .vo-bus")).to_be_visible()
        await expect(office.locator(".or-live, .vo-side")).to_have_count(0)
        await expect(office.locator(".vo-sla")).to_contain_text("SLA")
        await expect(office.locator("[data-vo-card='FIXTURE-SAME']")).to_have_count(1)
        await expect(office.locator("[data-vo-card='FIXTURE-DUET']")).to_have_count(0)
        await expect(office.locator("[data-vo-station=dispatch] .vo-furniture")).to_be_visible()
        assert await office.locator(".vo-scene").evaluate(
            "el => getComputedStyle(el).gridTemplateAreas.includes('bus')"
        )
        await expect(office.locator(".vo-hall .vo-current").first).to_be_visible()
        assert await office_fixture.browser.no_sideways_scroll(page)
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
            floor.style.setProperty('--vo-room-width',(24+180*Math.max(1,Math.min(3,Math.ceil(Math.sqrt(count)))))+'px');
            patchChildren(floor,sceneView({stations,people:Array.from({length:count},(_,n)=>member(n)),
              known:true,loading:false,empty:null},on),true);
            await new Promise(resolve=>setTimeout(resolve,360));
            const hall=floor.querySelector('.vo-hall'), avatars=[...hall.querySelectorAll('.portrait')];
            const overflow=[...floor.querySelectorAll('button,.vo-current')].some(el=>el.scrollWidth>el.clientWidth+1);
            sizes.push({count,shown:avatars.length,height:hall.offsetHeight,width:hall.offsetWidth,overflow});
          }
          const first=floor.querySelector('.vo-person'), state=first.parentElement.querySelector('.vo-current-state');
          const above=state.getBoundingClientRect().bottom<=first.querySelector('.portrait').getBoundingClientRect().top;
          first.click(); floor.querySelector('[data-vo-card="REAL-42"]').click();
          return {sizes,above,word:state.textContent,clicks,nested:floor.querySelectorAll('button button').length};
        }""")
        assert all(row["shown"] == row["count"] and not row["overflow"] for row in result["sizes"])
        assert result["sizes"][3]["height"] > result["sizes"][4]["height"]
        assert result["above"] and result["word"] == "неизвестно"
        assert result["clicks"] == ["person-0", ["main", "REAL-42"]]
        assert result["nested"] == 0
        assert not errors
    finally:
        await page.context.close()
