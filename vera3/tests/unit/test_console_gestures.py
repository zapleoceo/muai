"""Жесты и касания пульта Vera OS в Chromium на 320/375/768/1280 (тест Astra, ревью 9325)."""
from __future__ import annotations

import asyncio
import os
import re
import tempfile
from pathlib import Path

import pytest
import test_console_browser as browser
from test_console_browser import console_token, go, session, studio_api

# pytest discovers fixtures in the test module's own namespace.
served = browser.served
chromium = browser.chromium

# снимки туда же, куда остальные браузерные тесты; без CONSOLE_SHOTS — во временную папку
folder = Path(os.environ.get("CONSOLE_SHOTS") or tempfile.gettempdir()) / "gestures"
folder.mkdir(parents=True, exist_ok=True)

async def swipe(ctx, page, node):
    rect = await node.bounding_box()
    y = rect['y'] + min(62, rect['height']/2)
    session_cdp = await ctx.new_cdp_session(page)
    for step in range(12):
        await session_cdp.send("Input.dispatchTouchEvent", {
            "type": "touchStart" if not step else "touchMove",
            "touchPoints": [{"x": rect["x"]+rect["width"]*(.84-.059*step), "y": y, "id": 3}]
        })
        await page.wait_for_timeout(22)
    await session_cdp.send("Input.dispatchTouchEvent", {"type":"touchEnd","touchPoints":[]})
    await page.wait_for_timeout(650)
    await session_cdp.detach()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280, 768, 320])
async def test_gestures(served, chromium, width):
    touch = width < 851
    ctx = await chromium.new_context(viewport={"width":width, "height":820}, has_touch=touch,
                                     is_mobile=touch, reduced_motion="reduce")
    await ctx.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await ctx.route(re.compile(r"/console/api/studio/"),studio_api)
    p=await ctx.new_page()
    p.set_default_timeout(7000)
    errors=[]
    p.on("pageerror",lambda e: errors.append(str(e)))
    try:
        await p.goto(served+"/console/#summary")
        win=p.locator(".win:visible")
        ans=p.locator("#launcher").locator(".ask input").first
        await ans.wait_for()
        assert await p.locator("#bar").evaluate("el => el.scrollWidth <= el.clientWidth")
        await p.screenshot(path=folder/f"{width}-home.png")
        assert await p.locator("#dock").evaluate(
            "d => getComputedStyle(d).flexDirection") == "row"
        assert await p.locator("#dock").evaluate("""d => [...d.querySelectorAll('button *:not(svg *)')].every(b =>
          b.getBoundingClientRect().bottom<=d.getBoundingClientRect().bottom+1)""")
        await ans.fill("Мой черновик")
        await ans.press("Home")
        for _ in range(3):
            await ans.press("Shift+ArrowRight")
        assert await ans.evaluate("e => e.value.slice(e.selectionStart,e.selectionEnd)")=="Мой"
        await ans.press("Tab")
        assert await p.evaluate("document.activeElement.tagName")=="BUTTON"
        await p.keyboard.press("Shift+Tab")
        assert await ans.evaluate("e=>e===document.activeElement")
        await p.locator("#dock [data-id='team']").click()
        directory = p.locator(".ag-directory > summary")
        if touch:
            await directory.tap()
        else:
            await directory.click()
        await p.locator(".ag-directory .ag-found").first.wait_for()
        await p.wait_for_url("**/#agents-live")
        await go(p,"office","summary")
        await ans.wait_for()
        await go(p,"office","inbox")
        assert await ans.input_value()=="Мой черновик"
        if touch:
            side=win.locator("aside")
            menu=win.locator(".sections-menu select")
            if await menu.is_visible():
                await swipe(ctx,p,side)
                assert await side.evaluate("e=>e.scrollLeft>0")
                await menu.select_option("events")
                await p.wait_for_url("**/#events")
                await menu.select_option("tasks")
            else:
                await win.locator("[data-section=tasks]").tap()
        else:
            grip=win.locator(".grip")
            b=await grip.bounding_box()
            original=await win.bounding_box()
            await p.mouse.move(b["x"]+16,b["y"]+16)
            await p.mouse.down()
            await p.mouse.move(b["x"]-154,b["y"]-64,steps=12)
            await p.mouse.up()
            small=await win.bounding_box()
            assert small["width"] == pytest.approx(original["width"]-170,abs=1)
            assert small["height"] == pytest.approx(original["height"]-80,abs=1)
            title=win.locator(".titlebar strong")
            b=await title.bounding_box()
            await p.mouse.move(b["x"]+12,b["y"]+6)
            await p.mouse.down()
            await p.mouse.move(b["x"]+88,b["y"]+52,steps=12)
            await p.mouse.up()
            dragged=await win.bounding_box()
            assert dragged["x"] == pytest.approx(small["x"]+76,abs=1)
            await title.dblclick()
            stage = await p.locator("#stage").bounding_box()
            assert (await win.bounding_box())["width"] == pytest.approx(stage["width"], abs=1)
            await title.dblclick()
            assert (await win.bounding_box())==dragged
            await go(p,"office","events")
            # The window shell opens before the guard log and its data load.
            # The journal of a fresh base is short: the open rule settings make it taller than the window.
            await win.locator("[data-view=events]").get_by_role("button", name="Настроить правила").click()
            await win.locator("[data-view=events] [data-guard]").first.wait_for()
            content = win.locator(".content")
            assert await content.evaluate("el => el.scrollHeight > el.clientHeight"), "Guard log must scroll"
            await content.hover()
            await p.mouse.wheel(0,570)
            for _ in range(40):
                if await content.evaluate("el => el.scrollTop>0"):
                    break
                await asyncio.sleep(.05)
            else:
                pytest.fail("No vertical scroll after mouse wheel")
            await win.locator("[data-section=tasks]").click()
        board=win.locator(".board")
        await board.wait_for()
        await p.screenshot(path=folder/f"{width}-tasks.png")
        assert not await win.locator(".kjump").count()
        assert await board.evaluate("e=>e.scrollWidth<=e.clientWidth")
        card=board.locator("[data-column=me] .kcard").first
        await card.press("Space")
        await win.locator("dialog[open]").wait_for()
        await p.keyboard.press("Escape")
        await p.wait_for_url("**/#tasks")
        await p.keyboard.press('Control+k')
        search=win.locator("input[type=search]:visible")
        await search.fill("Рабочий стол")
        await search.press("Enter")
        await p.locator("#launcher").wait_for()
        theme = p.get_by_role("button", name="Тёмная тема")
        assert await theme.get_attribute("aria-pressed") == "true"
        await theme.click()
        assert await p.locator("body.dark").count() == 0
        await theme.click()
        assert await p.locator("body.dark").count() == 1
        await p.screenshot(path=folder/f"{width}-dark.png")
        assert await ans.input_value()=="Мой черновик"
        assert not errors
    except Exception:
        print("errors",width,errors,p.url)
        await p.screenshot(path=folder/f"{width}-fail.png")
        raise
    finally:
        await ctx.close()
