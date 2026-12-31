"""Помощники kit.js в настоящем Chromium: тег, карточка, таблица, тон тоста, занятая кнопка."""
from __future__ import annotations

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio

_BUILD = """async () => {
  const kit = await import('./static/js/kit.js');
  const host = document.createElement('div');
  host.id = 'kit';
  host.style.cssText = 'position:fixed;inset:0;overflow:auto;z-index:99999;background:var(--bg)';
  document.body.append(host);
  const heads = ['Исполнитель', 'Карточка', 'Состояние', 'Сколько', 'Очередь', 'Проект'];
  const row = ['<b>Атлас</b>', 'Сверить отчёт за прошедшую неделю', kit.tag('в работе', 'good'),
    '12 минут', 'общая очередь', 'Пульт'];
  const toggle = kit.h('input', {type:'checkbox', checked:true});
  const tab = cls => kit.h('button', {class:cls, 'aria-pressed':'true'}, 'Раздел');
  host.append(kit.box('tabs', tab('')), kit.box('subsections', tab('subtab')),
    kit.h('label', {class:'check'}, toggle, 'Уведомления'),
    kit.tag('<b>x</b>', 'нет такого'), kit.card('<b>Заголовок</b>', '<i>текст</i>'),
    kit.table('Занято', heads, [row]), kit.table('Пусто', heads, []), kit.table('Ждём', heads, null));
}"""

_TOAST = """async args => {
  const {toast} = await import('./static/js/kit.js');
  toast(...args);
  const el = document.querySelector('#toast');
  return [el.getAttribute('role'), el.dataset.tone, el.textContent];
}"""

_PENDING = """async () => {
  const {button, pending} = await import('./static/js/kit.js');
  const el = button('Сохранить', null, 'primary', 'check');
  let release, calls = 0;
  const work = () => { calls += 1; return new Promise((ok, fail) => { release = fail; }); };
  const first = pending(el, work);
  await pending(el, work);
  const during = [el.disabled, el.getAttribute('aria-busy'), el.textContent, calls];
  release(new Error('отказ'));
  const error = await first.catch(e => e.message);
  return {during, error, after: [el.disabled, el.getAttribute('aria-busy'), el.textContent,
    el.querySelectorAll('svg').length]};
}"""


@pytest.mark.parametrize("width", [375, 1280])
async def test_tag_card_and_table(served, chromium, width):
    page, errors = await shared.open_console(chromium, served, width)
    try:
        await page.locator("#dock button").first.wait_for()
        await page.evaluate("dark => document.body.classList.toggle('dark', dark)", width == 1280)
        await page.evaluate(_BUILD)
        host = page.locator("#kit")
        assert await host.locator("b, i").count() == 0
        assert await host.locator(":scope > .tag").get_attribute("class") == "tag tone-neutral"
        assert await host.locator(".tile > h3").inner_text() == "<b>Заголовок</b>"
        assert await host.locator(".kit-table .tag.tone-good").inner_text() == "в работе"
        note = host.get_by_role("table", name="Пусто").locator(".kit-note")
        assert await note.inner_text() == "Нет данных"
        assert (await note.bounding_box())["height"] == 60
        note = host.get_by_role("table", name="Ждём").locator(".kit-note")
        assert await note.inner_text() == "Загрузка…"
        assert (await note.bounding_box())["height"] == 32
        table = host.get_by_role("table", name="Занято")
        metrics = """el => { const css = getComputedStyle(el);
            return [el.getBoundingClientRect().height, css.paddingInlineStart, css.fontSize, css.lineHeight]; }"""
        assert await table.get_by_role("columnheader").first.evaluate(metrics) == [33, "16px", "11px", "20px"]
        height, *style = await table.get_by_role("cell").first.evaluate(metrics)
        assert height == pytest.approx(32, abs=1)
        assert style == ["16px", "12px", "20px"]
        tabs = await host.get_by_role("button", name="Раздел").evaluate_all("""tabs => tabs.map(el => [
            el.getBoundingClientRect().height, getComputedStyle(el).borderRadius])""")
        assert tabs == [[20, "10px"], [20, "10px"]]
        check = host.get_by_role("checkbox", name="Уведомления")
        expected_fill = "rgb(64, 156, 255)" if width == 1280 else "rgb(0, 105, 217)"
        assert await check.evaluate("""el => { const css = getComputedStyle(el);
            return [css.width, css.height, css.borderRadius, css.backgroundColor]; }""") == [
                "16px", "16px", "6px", expected_fill]
        label = host.locator("label.check")
        assert (await label.bounding_box())["height"] == 32
        await label.click(position={"x": 4, "y": 3})
        assert not await check.is_checked()
        await check.press("Space")
        assert await check.is_checked()
        wrap = host.locator(".kit-scroll").first
        if width == 375:
            assert await wrap.evaluate("el => el.scrollWidth > el.clientWidth")
            assert await shared.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_automation_list_empty_and_error_states(served, chromium, width):
    page, errors = await shared.open_console(chromium, served, width)
    failure = False

    async def respond(route):
        if failure:
            await route.fulfill(status=503, json={"detail": "Синтетический сбой"})
        else:
            await route.fulfill(json={"rules": [], "agents": [], "scheduler_enabled": True,
                                      "counts": {"time": 0, "event": 0, "on": 0, "paused": 0}})

    await page.route("**/api/automation", respond)
    try:
        await page.goto(f"{served}/console/?agents=1#automation")
        await page.evaluate("dark => document.body.classList.toggle('dark', dark)", width == 1280)
        empty = page.locator(".auto-list > .empty").get_by_text("Нет правил под выбранные условия")
        await empty.wait_for()
        assert (await empty.bounding_box())["height"] == 240
        assert await empty.evaluate("el => getComputedStyle(el).padding") == "40px 16px"
        failure = True
        await page.reload()
        error = page.locator(".auto-list > .auto-list-error")
        await error.get_by_text("Синтетический сбой").wait_for()
        assert (await error.bounding_box())["height"] == 104
        assert await error.evaluate("el => getComputedStyle(el).padding") == "40px 16px"
        assert await shared.no_sideways_scroll(page)
        assert len(errors) == 1 and "status of 503" in errors[0]
    finally:
        await page.context.close()


async def test_toast_tone_and_pending_button(served, chromium):
    page, errors = await shared.open_console(chromium, served, 1280)
    try:
        await page.locator("#dock button").first.wait_for()
        assert await page.evaluate(_TOAST, ["Готово"]) == ["status", "info", "Готово"]
        assert await page.evaluate(_TOAST, ["Сбой", "error"]) == ["alert", "error", "Сбой"]
        saved = await page.evaluate(_TOAST, ["Сохранено", "success"])
        assert saved == ["status", "success", "Сохранено"]
        result = await page.evaluate(_PENDING)
        assert result["during"] == [True, "true", "Отправка…", 1]
        assert result["error"] == "отказ"
        assert result["after"] == [False, None, "Сохранить", 1]
        assert not errors
    finally:
        await page.context.close()
