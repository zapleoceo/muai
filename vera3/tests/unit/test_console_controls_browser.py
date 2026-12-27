# ruff: noqa: F811 - фикстуры браузера берутся из соседнего файла
"""Общие элементы Пульта: список, календарь и окно «Новая задача» — мышью, клавишами и касанием."""
from __future__ import annotations

import json
import re

import pytest
from test_console_browser import chromium, open_console, served, shot  # noqa: F401

pytestmark = pytest.mark.asyncio
CATALOG = {"projects": [
    {"key": "vera", "label": "Вера", "aliases": [], "area": "personal"},
    {"key": "garden", "label": "Сад", "aliases": [], "area": "personal"},
    {"key": "itstep", "label": "IT STEP", "aliases": ["sinos"], "area": "work"},
]}
INSIDE = """e => { const r = e.getBoundingClientRect();
  return r.top >= 0 && r.left >= 0 && r.bottom <= innerHeight && r.right <= innerWidth && e.scrollHeight <= e.clientHeight + 1; }"""
FIELDS = """async () => {
  const {h} = await import('./static/js/kit.js');
  const form = h('form', {id:'probe'},
    h('input', {type:'date', 'aria-label':'День', value:'2026-12-10', min:'2026-12-03'}),
    h('input', {type:'month', 'aria-label':'Месяц', value:'2026-12'}),
    h('select', {'aria-label':'Цвет'}, h('option', {value:'a'}, 'Алый'), h('option', {value:'b', disabled:true}, 'Белый'),
      h('option', {value:'c'}, 'Синий')));
  window.seen = [];
  form.addEventListener('change', e => window.seen.push(e.target.value));
  form.style.cssText = 'position:fixed;top:' + Math.round(innerHeight * .55) + 'px;left:8px;width:220px;z-index:9000';
  document.body.append(form);
}"""


async def new_task(chromium, served, width):
    page, errors = await open_console(chromium, served, width, "#tasks")
    await page.set_viewport_size({"width": width, "height": 900})
    await page.route(re.compile(r"/api/office-projects"), lambda route: route.fulfill(
        content_type="application/json", body=json.dumps(CATALOG)))
    menu = "Vera OS" if width <= 850 else "Создать"
    await page.locator("#bar").get_by_role("button", name=menu, exact=True).click()
    await page.locator("#popover").get_by_role("button", name="Новая задача").click()
    sheet = page.get_by_role("dialog", name="Новая задача")
    await sheet.wait_for()
    return page, sheet, errors


@pytest.mark.parametrize("width", [375, 1280])
async def test_new_task_lists_open_and_are_chosen(served, chromium, sqlite_db, width):
    page, sheet, errors = await new_task(chromium, served, width)
    assert not await sheet.get_by_role("button", name=re.compile("Развернуть|Назад")).count()
    await sheet.get_by_placeholder("Что нужно сделать?").fill("Проверить полив")
    project = sheet.get_by_label("Проект", exact=True)
    await project.click()
    options = page.get_by_role("listbox").get_by_role("option")
    # Поле уже заполнено, а выбирать всё равно есть из чего: известные коды и проекты каталога.
    await options.filter(has_text="Сад").wait_for()
    assert await options.count() == 7  # IT STEP ведётся только в Jira и не предлагается
    await shot(page, f"{width}-controls-project")
    assert await sheet.evaluate("e => e.scrollWidth <= e.clientWidth")
    box = await page.locator(".ctl-pop").bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    await page.keyboard.press("Escape")
    assert not await page.get_by_role("listbox").count()
    assert await sheet.is_visible()
    assert await sheet.get_by_placeholder("Что нужно сделать?").input_value() == "Проверить полив"
    await project.click()
    await options.filter(has_text="Сад").click()
    assert await project.input_value() == "garden"

    priority = sheet.get_by_label("Приоритет", exact=True)
    await priority.focus()
    await page.keyboard.press("Enter")
    await page.keyboard.press("ArrowUp")
    await page.keyboard.press("Enter")
    assert await priority.input_value() == "1"
    assert await priority.evaluate("e => e === document.activeElement")

    await sheet.get_by_placeholder("Как понять, что задача выполнена?").fill("Полив включается по расписанию")
    async with page.expect_request("**/api/studio/tasks") as sent:
        await sheet.get_by_role("button", name="Добавить в очередь").click()
    body = (await sent.value).post_data_json
    assert (body["project"], body["priority"]) == ("garden", 1)
    await sheet.wait_for(state="detached")
    assert not errors
    await page.context.close()


async def test_new_project_code_can_be_typed(served, chromium, sqlite_db):
    page, sheet, errors = await new_task(chromium, served, 1280)
    project = sheet.get_by_label("Проект", exact=True)
    await project.click()
    search = page.get_by_role("combobox", name="Поиск: Проект")
    await search.fill("ver")
    assert await page.get_by_role("listbox").get_by_role("option").all_inner_texts() == ["Вера", "Veranda", "Добавить «ver»"]
    await search.fill("Orchard")
    await page.keyboard.press("Enter")
    assert await project.input_value() == "Orchard"
    await sheet.get_by_role("button", name="Отмена").click()
    await sheet.wait_for(state="detached")
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_calendar_by_mouse_and_keys(served, chromium, sqlite_db, width):
    page, errors = await open_console(chromium, served, width)
    await page.evaluate(FIELDS)
    day = page.get_by_label("День", exact=True)
    calendar = page.get_by_role("dialog", name="День")
    await day.click()
    await calendar.wait_for()
    await shot(page, f"{width}-controls-calendar")
    assert await page.locator(".ctl-pop").evaluate(INSIDE)
    assert await calendar.get_by_role("button", name="2 Декабрь 2026", exact=True).is_disabled()
    await calendar.get_by_role("button", name="17 Декабрь 2026", exact=True).click()
    assert await day.input_value() == "2026-12-17"
    await day.press("Alt+ArrowDown")
    for key in ("ArrowRight", "ArrowDown", "PageDown", "Enter"):
        await page.keyboard.press(key)
    assert await day.input_value() == "2027-01-25"
    month = page.get_by_label("Месяц", exact=True)
    await month.click()
    await page.get_by_role("button", name="Март 2026").click()
    assert await month.input_value() == "2026-03"
    await month.click()
    await page.get_by_role("button", name="Очистить").click()
    assert await month.input_value() == ""
    assert await page.evaluate("window.seen") == ["2026-12-17", "2027-01-25", "2026-03", ""]
    assert not errors
    await page.context.close()


async def test_list_skips_disabled_and_finds_by_letters(served, chromium, sqlite_db):
    page, errors = await open_console(chromium, served, 1280)
    await page.evaluate(FIELDS)
    colour = page.get_by_label("Цвет", exact=True)
    await colour.press("ArrowDown")
    await page.keyboard.press("ArrowDown")
    await page.keyboard.press("Enter")
    assert await colour.input_value() == "c"
    await colour.click()
    # Раскладки Playwright не знают кириллицу: событие клавиши отправляем сами.
    for letter in "ал":
        await page.get_by_role("listbox").dispatch_event("keydown", {"key": letter})
    await page.keyboard.press("Enter")
    assert await colour.input_value() == "a"
    await colour.click()
    await page.mouse.click(600, 30)
    assert not await page.get_by_role("listbox").count()
    assert not errors
    await page.context.close()


async def test_tap_opens_the_same_list_on_a_phone(served, chromium, sqlite_db):
    original = chromium.new_context

    async def touch(**options):
        return await original(**options, has_touch=True, is_mobile=True)

    chromium.new_context = touch
    page, errors = await open_console(chromium, served, 375)
    await page.evaluate(FIELDS)
    await page.get_by_label("Цвет", exact=True).tap()
    await page.get_by_role("listbox").get_by_role("option", name="Синий").tap()
    assert await page.get_by_label("Цвет", exact=True).input_value() == "c"
    assert not errors
    await page.context.close()
