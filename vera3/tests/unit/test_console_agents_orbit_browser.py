"""Map scopes, real traffic and live DOM patches in Chromium."""

import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_agent_orbit_live_events(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    try:
        for sheet in ("agents-screen", "agents-orbit"):
            await page.add_style_tag(url=f"{served}/console/static/css/{sheet}.css")
        await page.evaluate("""async () => {
          const {agentMap} = await import('./static/js/views/agents-map.js');
          const {patchChildren} = await import('./static/js/patch.js');
          const host = document.createElement('div');
          host.style.cssText = 'position:fixed;inset:0;overflow:auto;z-index:99999;container-type:inline-size;background:var(--bg)';
          document.body.append(host);
          const people = Array.from({length:14}, (_,i)=>({actor:{agent:'codex',session:'Unit'+i},
            label:'Агент '+i,registration:'fixture'+i,alive:true}));
          const event = {source:{agent:'dispatcher'},target:people[0].actor,
            at:new Date().toISOString(),label:'Назначение',title:'Проверка карты'};
          const items = [{...event,id:'event:1'}];
          const data = {dispatcher:{name:'Диспетчер',alive:true},activity:{items},profiles:[],
            managed:["pm","sniffer","embedding","triage","media-vision","studio","session-parser","otk",
              "Аналитика","Документы","Планирование","Редактура","Подключения"]
              .map(id=>({id,name:id}))};
          let current = null;
          function choose(id) { current = current === id ? null : id; draw(); }
          function controls(a) {
            const el = document.createElement('div');
            el.className = 'ag-settings';
            el.dataset.active = String(a?.kind === 'actor');
            return el;
          }
          function draw() {
            patchChildren(host, [agentMap(data,people,current,choose,()=>{},()=>null,controls)]);
          }
          window.updateMap = async (id, target=true, source=event.source) => {
            if (id) items.unshift({...event,id,source,target:target ? event.target : null});
            draw();
            await Promise.resolve();
            return host.querySelectorAll('.am-light animateMotion').length;
          };
          draw();
        }""")
        nodes = page.locator(".am-node")
        assert await nodes.count() == 16
        assert await page.locator('.am-node[aria-label="Разработка"] .am-size').text_content() == "14"
        vera = page.locator('.am-node[data-kind="coordinator"]')
        assert await vera.locator(".am-node-icon").evaluate("""icon => {
          const style = getComputedStyle(icon);
          return style.borderRadius === "50%" && style.backgroundImage.includes("radial-gradient");
        }""")
        assert await page.locator(".am-node:not([data-kind=coordinator]) .am-node-icon").evaluate_all(
            "icons => icons.every(icon => getComputedStyle(icon).borderRadius !== '50%')"
        )
        assert await nodes.evaluate_all("""nodes => {
          const rects = nodes.map(n => n.getBoundingClientRect());
          const box = nodes[0].parentElement.getBoundingClientRect();
          return rects.every((a,i) => a.left >= box.left && a.right <= box.right &&
            a.top >= box.top && a.bottom <= box.bottom &&
            rects.slice(i+1).every(b => a.left >= b.right || b.left >= a.right ||
                                         a.top >= b.bottom || b.top >= a.bottom));
        }""")
        assert await page.locator(".am-lines > path[marker-end][d]").count() == 1
        assert await page.locator(".am-direction").text_content() == "Диспетчер→Агент 0"
        assert await page.evaluate("updateMap('event:2')") == 0
        await page.emulate_media(reduced_motion="no-preference")
        assert await page.evaluate("updateMap()") == 0
        assert await page.evaluate("updateMap('event:3')") == 1
        assert await page.locator(".am-scroll").evaluate("""scroller => {
          const center = scroller.querySelector('[data-center=true]').getBoundingClientRect();
          const box = scroller.getBoundingClientRect();
          return Math.abs(center.y + center.height / 2 - box.y - box.height / 2) < 16;
        }""")
        assert await page.locator(".am-scroll").evaluate("""scroller => {
          const box = scroller.getBoundingClientRect();
          return [...scroller.querySelectorAll('.am-node')].every(n => {
            const r = n.getBoundingClientRect();
            return r.bottom <= box.top || r.top >= box.bottom ||
                   (r.top >= box.top && r.bottom <= box.bottom);
          });
        }""")
        if width == 375:
            assert await page.locator(".am-scroll").evaluate("""scroller => {
              scroller.scrollTop = 0;
              const box = scroller.getBoundingClientRect();
              const vera = scroller.querySelector('[data-kind=coordinator]').getBoundingClientRect();
              return vera.top >= box.top && vera.bottom <= box.bottom;
            }""")
        await browser.shot(page, f"agents-orbit-{width}")
        assert await page.evaluate("updateMap()") == 0
        if width == 1280:
            scroller = page.locator(".am-scroll")
            assert await scroller.evaluate("el => el.scrollHeight <= el.clientHeight + 1")
            await page.set_viewport_size({"width": width, "height": 490})
            await page.wait_for_function("""() => {
              const el = document.querySelector('.am-scroll');
              return el.scrollHeight > el.clientHeight && el.getBoundingClientRect().bottom <= innerHeight;
            }""")
            await page.set_viewport_size({"width": width, "height": 800})
            await page.wait_for_function("""() => {
              const el = document.querySelector('.am-scroll');
              return el.scrollHeight <= el.clientHeight + 1;
            }""")
        assert await page.evaluate("updateMap('event:4',false)") == 0
        assert await page.locator(".am-lines > path").count() == 1
        assert await page.locator(".am-history li").count() == 4
        await vera.click()
        assert await page.locator(".am-panel[data-focus=coordinator] .am-selection[data-kind=coordinator]").is_visible()
        assert await page.locator(".am-scroll").is_visible()
        await vera.click()
        await page.locator('.am-node[aria-label="Разработка"]').click()
        assert await nodes.count() == 15
        assert await page.locator(".am-history li").count() == 3
        assert await page.locator(".am-lines > path").count() == 0
        assert await page.evaluate("updateMap('event:5',true,{agent:'codex',session:'Unit1'})") == 1
        assert await page.locator(".am-lines > path").count() == 1
        await browser.shot(page, f"agents-orbit-group-{width}")
        await page.locator('.am-node[aria-label="Агент 0"]').click()
        assert await page.locator('.am-panel[data-focus="actor"]').is_visible()
        assert await page.locator(".am-scroll").is_visible()
        assert await page.locator(".am-orbit").evaluate("""map => {
          const a = map.querySelector(".am-graphic").getBoundingClientRect();
          const b = map.querySelector(".am-panel").getBoundingClientRect();
          return a.bottom <= b.top || a.right <= b.left;
        }""")
        if width == 375:
            await page.locator(".am-return").click()
        await page.locator(".am-back").click()
        await page.locator('.am-node[aria-label="ОТК"]').click()
        assert await page.locator(".am-node[data-center=true]").get_attribute("aria-label") == "ОТК"
        await page.locator(".am-back").click()
        assert await page.locator('.am-node[aria-label="Вера"]').is_visible()
        assert not errors
    finally:
        await page.context.close()
