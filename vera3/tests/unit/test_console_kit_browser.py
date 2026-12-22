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
  host.append(kit.tag('<b>x</b>', 'нет такого'), kit.card('<b>Заголовок</b>', '<i>текст</i>'),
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
        await page.evaluate(_BUILD)
        host = page.locator("#kit")
        assert await host.locator("b, i").count() == 0
        assert await host.locator(":scope > .tag").get_attribute("class") == "tag tone-neutral"
        assert await host.locator(".tile > h3").inner_text() == "<b>Заголовок</b>"
        assert await host.locator(".kit-table .tag.tone-good").inner_text() == "в работе"
        note = host.get_by_role("table", name="Пусто").locator(".kit-note")
        assert await note.inner_text() == "Нет данных"
        note = host.get_by_role("table", name="Ждём").locator(".kit-note")
        assert await note.inner_text() == "Загрузка…"
        wrap = host.locator(".kit-scroll").first
        if width == 375:
            assert await wrap.evaluate("el => el.scrollWidth > el.clientWidth")
            assert await shared.no_sideways_scroll(page)
        assert not errors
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
