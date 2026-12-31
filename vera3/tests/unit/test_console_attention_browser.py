"""Счётчик «что зависло» на пунктах меню: кольцо, ноль, вложенные разделы, телефон."""
from __future__ import annotations

import json
import re

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session
from test_console_live_store_browser import PROBES

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

RING = "#dock [data-id='office'] .attn"


async def open_with(chromium, served, width, summary):
    """Пульт, у которого сервер отвечает заданной сводкой; `summary["body"]` можно менять на ходу."""
    context = await chromium.new_context(viewport={"width": width, "height": browser.WIDTHS[width]},
                                         reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.add_init_script(PROBES)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    await context.route("**/api/desktop/attention", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(summary["body"])))
    page = await context.new_page()
    page.set_default_timeout(10000)
    await page.goto(f"{served}/console/#summary")
    return page


def sections(**counts):
    return {"sections": {key: {"questions": q, "blocked": b} for key, (q, b) in counts.items()}, "unavailable": []}


@pytest.mark.parametrize("width", [375, 1280])
async def test_ring_shows_both_arcs_and_one_number_before_any_section_is_opened(served, chromium, width):
    page = await open_with(chromium, served, width, {"body": sections(tasks=(3, 0), sla=(0, 2))})
    ring = page.locator(RING)
    await ring.wait_for()
    assert await page.locator(".win:visible").count() == 0  # раздел не открывали
    assert await ring.inner_text() == "5"  # одна общая цифра: вопросы и блокировки вместе
    assert await ring.get_attribute("title") == "3 вопроса, 2 блокировки"
    assert await ring.get_attribute("aria-label") == "3 вопроса, 2 блокировки"
    arcs = ring.locator(".attn-arc")
    assert await arcs.count() == 2
    blue, red = [
        await ring.locator(f".attn-arc.{kind}").first.get_attribute("stroke-dasharray")
        for kind in ("questions", "blocked")
    ]
    assert float(blue.split()[0]) > float(red.split()[0]) > 0  # длина по доле
    palette = await page.evaluate("""() => {
      const read = (name) => { const probe = document.createElement('i'); probe.style.color = `var(${name})`;
        document.body.append(probe); const color = getComputedStyle(probe).color; probe.remove(); return color; };
      const arc = (kind) => getComputedStyle(document.querySelector(`#dock [data-id=office] .attn-arc.${kind}`)).stroke;
      return {questions: [arc('questions'), read('--accent-fill')], blocked: [arc('blocked'), read('--critical')]};
    }""")
    assert all(a == b for a, b in palette.values())  # цвета из токенов темы
    assert await browser.no_sideways_scroll(page)
    await browser.shot(page, f"{width}-attention-ring")


async def test_small_share_arc_stays_visible(served, chromium):
    page = await open_with(chromium, served, 1280, {"body": sections(tasks=(1, 60))})
    await page.locator(RING).wait_for()
    lengths = [float((await page.locator(f"{RING} .attn-arc.{kind}").get_attribute("stroke-dasharray")).split()[0])
               for kind in ("questions", "blocked")]
    assert lengths[0] > 0.05 * 62.8  # одна из 61 всё равно видна (длина окружности 62,8)
    assert await page.locator(RING).inner_text() == "61"


async def test_single_kind_is_a_full_ring_and_big_numbers_are_capped(served, chromium):
    page = await open_with(chromium, served, 1280, {"body": sections(tasks=(0, 120))})
    ring = page.locator(RING)
    await ring.wait_for()
    assert await ring.locator(".attn-arc").count() == 1 and await ring.locator(".attn-arc.blocked").count() == 1
    assert await ring.inner_text() == "99+" and await ring.get_attribute("title") == "120 блокировок"


async def test_zero_means_no_counter_and_unknown_keeps_the_previous_number(served, chromium):
    summary = {"body": sections(tasks=(2, 1))}
    page = await open_with(chromium, served, 1280, summary)
    await page.locator(RING).wait_for()
    # Источник не ответил: число не превращается в ноль.
    summary["body"] = {"sections": {}, "unavailable": ["tasks"]}
    async with page.expect_response("**/api/desktop/attention"):
        await page.evaluate("emit('resync', {}, 100000)")
    await page.wait_for_timeout(300)
    assert await page.locator(RING).inner_text() == "3"
    # Ответил нулём: счётчика нет ни на кнопке дока, ни на пункте.
    summary["body"] = sections(tasks=(0, 0))
    await page.evaluate("emit('resync', {}, 100001)")
    await page.locator(RING).wait_for(state="detached")
    await page.locator("#dock [data-id='office']").click()
    await browser.window(page, "office").locator("aside [data-section='tasks']").wait_for()
    assert await browser.window(page, "office").locator(".attn").count() == 0


async def test_nested_section_sums_into_parent_on_desktop_menu(served, chromium):
    body = sections(tasks=(1, 0), sla=(0, 2), **{"prompt-proposals": (0, 0)})
    page = await open_with(chromium, served, 1280, {"body": body})
    await page.locator(RING).wait_for()
    await page.locator("#dock [data-id='office']").click()
    item = browser.window(page, "office").locator("aside [data-section='tasks'] .attn")
    await item.wait_for()
    assert await item.evaluate("""ring => {
        const box = ring.getBoundingClientRect();
        const svg = ring.querySelector('svg').getBoundingClientRect();
        return svg.width === box.width && svg.height === box.height &&
               svg.x === box.x && svg.y === box.y;
    }""")
    assert await item.get_attribute("title") == "1 вопрос, 2 блокировки"
    assert await page.locator(RING).get_attribute("title") == "1 вопрос, 2 блокировки"  # окно в доке — сумма разделов


async def test_every_window_gets_its_own_dock_counter(served, chromium):
    body = sections(tasks=(1, 0), finance=(4, 0), **{"vera-approvals": (2, 0)})
    page = await open_with(chromium, served, 1280, {"body": body})
    for app, expect in (("office", "1"), ("finance", "4"), ("vera", "2")):
        assert await page.locator(f"#dock [data-id='{app}'] .attn").inner_text() == expect
    assert await page.locator("#dock [data-id='broker'] .attn").count() == 0


async def test_phone_section_list_shows_counts(served, chromium):
    page = await open_with(chromium, served, 375, {"body": sections(tasks=(3, 2), sla=(0, 0))})
    await page.locator(RING).wait_for()
    await page.locator("#dock [data-id='office']").click()
    option = browser.window(page, "office").locator(".sections-menu option[value='tasks']")
    assert await option.text_content() == "Задачи · 3 вопроса, 2 блокировки"
    assert await browser.no_sideways_scroll(page)
    await browser.shot(page, "375-attention-menu")


async def test_signals_within_the_pause_become_one_read_at_its_end(served, chromium):
    """Десяток событий подряд: первое чтение сразу, второе одно, в конце паузы, и оно видит последнее изменение."""
    page = await open_with(chromium, served, 1280, {"body": sections()})
    await page.locator("#dock [data-id='office']").wait_for()
    seen = await page.evaluate("""async () => {
      const {store} = await import(new URL('store.js', document.querySelector('script[type=module]').src));
      const rest = ms => new Promise(done => setTimeout(done, ms));
      let now = 0, reads = 0;
      store.define('paused-test', {topics: ['paused-test'], pauseMs: 400, keyOf: () => '',
        load: async () => { reads += 1; return {meta: now}; }});
      store.subscribe('paused-test', () => {});
      await store.current('paused-test');
      await rest(450);
      for (now = 1; now < 10; now += 1) store.topic('paused-test', now);
      now = 9;
      await rest(100);
      const during = reads;
      await rest(700);
      return [during, reads, store.get('paused-test').meta];
    }""")
    assert seen == [2, 3, 9]
