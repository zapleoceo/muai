"""Данные держатся за видимым блоком: скрытое не читает, вернувшееся читает один раз."""
from __future__ import annotations

import pytest
from test_console_live_store_browser import (  # noqa: F401
    AT,
    chromium,
    new_page,
    served,
    task,
)

pytestmark = pytest.mark.asyncio

SETUP = """async () => {
  const at = name => new URL(name, document.querySelector('script[type=module]').src);
  const {readShown, wakeShown} = await import(at('visible.js'));
  const box = document.createElement('div');
  box.id = 'probe';
  box.style.cssText = 'position:fixed;inset:0 auto auto 0;width:50px;height:50px';
  document.body.append(box);
  window.reads = 0;
  window.answer = true;
  window.wakeShown = wakeShown;
  readShown(box, async () => { window.reads++; return window.answer; }, {topics: ['probe']});
}"""
HIDE_TAB = """hidden => {
  Object.defineProperty(document, 'hidden', {configurable: true, get: () => hidden});
  document.dispatchEvent(new Event('visibilitychange'));
}"""


async def _reads(page, expected):
    await page.wait_for_function("n => window.reads === n", arg=expected)
    await page.wait_for_timeout(150)
    assert await page.evaluate("window.reads") == expected


async def test_only_a_shown_block_reads_and_catches_up_once(served, chromium):  # noqa: F811
    context, page, problems = await new_page(chromium, served, 1280)
    await page.goto(f"{served}/console/")
    await page.evaluate(SETUP)
    await _reads(page, 1)
    await page.evaluate("wakeShown('other')")
    await _reads(page, 1)  # чужая тема не будит
    await page.evaluate("wakeShown('probe')")
    await _reads(page, 2)

    ways = {
        "скрыт": ("probe.hidden = true", "probe.hidden = false"),
        "далеко": ("probe.style.top = '5000px'", "probe.style.top = '0'"),
        "закрыт окном": ("probe.setAttribute('data-covered', '')", "probe.removeAttribute('data-covered')"),
        "удалён": ("window.kept = probe; kept.remove()", "document.body.append(kept)"),
    }
    expected = 2
    for hide, show in ways.values():
        await page.evaluate(hide)
        await page.wait_for_timeout(150)
        await page.evaluate("for (let i = 0; i < 5; i++) wakeShown('probe')")
        await _reads(page, expected)
        await page.evaluate(show)
        expected += 1
        await _reads(page, expected)
        await page.evaluate(hide)
        await page.wait_for_timeout(150)
        await page.evaluate(show)
        await _reads(page, expected)  # данные свежие: возврат ничего не читает

    await page.evaluate(HIDE_TAB, True)
    await page.evaluate("wakeShown('*'); wakeShown('probe')")
    await _reads(page, expected)
    await page.evaluate(HIDE_TAB, False)
    await _reads(page, expected + 1)
    assert problems == []
    await context.close()


async def test_a_minimized_desk_and_a_hidden_tab_send_nothing(served, chromium):  # noqa: F811
    context, page, _ = await new_page(chromium, served, 1280)
    await page.clock.install()
    await page.goto(f"{served}/console/#tasks")
    await page.locator('[data-view="tasks"]').wait_for()
    await page.wait_for_load_state("networkidle")
    await page.evaluate(HIDE_TAB, True)
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url) if "/api/" in r.url else None)
    for cursor in (301, 302):
        await page.evaluate(f"emit('change', {{topic: 'tasks', cursor: '{cursor}'}}, {cursor})")
        await page.clock.run_for(150_000)
    assert asked == []
    await page.evaluate(HIDE_TAB, False)
    async with page.expect_response("**/api/queue/**"):
        await page.clock.run_for(1_000)
    await context.close()


@pytest.mark.parametrize("section", ["home", "tasks", "inbox", "agents-live", "schedule", "log", "finance", "sources",
                                     "usage", "broker-requests", "vera-progress"])
async def test_a_section_reads_nothing_unseen_and_returns_with_one_read(served, chromium, section):  # noqa: F811
    context, page, _ = await new_page(chromium, served, 1280)
    await page.clock.install()
    await page.goto(f"{served}/console/#{section}")
    await page.wait_for_load_state("networkidle")
    await page.clock.run_for(5_000)  # отложенные чтения первого показа
    await page.wait_for_load_state("networkidle")
    await page.evaluate("document.activeElement?.blur()")
    await page.evaluate(HIDE_TAB, True)
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url) if "/api/" in r.url and r.method == "GET" else None)
    await page.clock.run_for(300_000)
    assert asked == []
    await page.evaluate(HIDE_TAB, False)
    await page.clock.run_for(1_000)
    await page.wait_for_timeout(300)
    assert len(asked) == len(set(asked)), asked
    await context.close()


BOARD = """async () => {
  const at = name => new URL(name, document.querySelector('script[type=module]').src);
  const {store} = await import(at('store.js'));
  const {tasksView} = await import(at('views/tasks.js'));
  const box = document.createElement('div');
  box.style.cssText = 'position:fixed;inset:0 auto auto 0;width:1000px;height:600px;overflow:auto;z-index:9999';
  document.body.append(box);
  const view = tasksView(box, {open: () => {}});
  await store.refresh('tasks');
  window.show = on => { box.style.display = on ? '' : 'none'; };
  window.goTo = group => view.aim({group});
  window.readBoard = () => store.refresh('tasks');
  window.scrolled = () => box.scrollTop;
  window.addEventListener('wheel', () => { window.wheeled = true; }, {capture: true});
  window.doneShown = () => {
    const head = box.querySelector('[data-column=done] .kcol-head')?.getBoundingClientRect();
    return !!head && head.height > 0 && head.top >= -2 && head.bottom <= 602;
  };
}"""


@pytest.mark.parametrize("moved", [False, True])
async def test_board_keeps_the_target_column_until_fresh_cards_arrive(served, chromium, moved):  # noqa: F811
    """Карточки добавились, пока доска была скрыта: цель остаётся на экране, пока человек не прокрутил сам."""
    context, page, problems = await new_page(chromium, served, 1280)
    items = [task(1)]

    async def board(route):
        await route.fulfill(json={"generated_at": AT, "tab": "active", "counts": {}, "cursor": len(items),
                                  "items": items, "done_day": {"all": 0}, "completed_count": 0})

    await context.route("**/api/queue/board*", board)
    try:
        await page.goto(f"{served}/console/#summary")
        await page.evaluate(BOARD)
        await page.evaluate("show(false)")
        items.extend(task(i) for i in range(2, 50))
        await page.evaluate("show(true); goTo('done')")
        await page.wait_for_function("() => doneShown()")
        if moved:
            await page.mouse.move(400, 300)
            await page.mouse.wheel(0, -2000)
            await page.wait_for_function("() => window.wheeled && scrolled() === 0")
        await page.evaluate("readBoard()")
        await page.wait_for_function("() => document.querySelectorAll('[data-task=\"T-49\"]').length > 0")
        await page.wait_for_timeout(200)
        assert await page.evaluate("doneShown()") is not moved
        if moved:
            assert await page.evaluate("scrolled()") == 0
        else:  # цель достигнута: следующее обновление уже не двигает страницу
            await page.evaluate("document.querySelector('[data-column=done]').closest('[style]').scrollTop = 0")
            items.append(task(50))
            await page.evaluate("readBoard()")
            await page.wait_for_timeout(200)
            assert await page.evaluate("scrolled()") == 0
        assert not problems
    finally:
        await context.close()
