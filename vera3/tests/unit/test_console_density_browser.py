"""Общий вид элементов: одна высота и одно скругление кнопок, полей и списков."""
# ruff: noqa: F811
from __future__ import annotations

import re

import pytest
from test_console_browser import (  # noqa: F401
    WIDTHS,
    chromium,
    open_console,
    pytestmark,
    served,
    window,
)

COMMON = ".primary, .plain, select, input:not([type=checkbox],[type=radio],[type=search],[type=hidden])"


@pytest.mark.parametrize(("app", "route"), [("broker", "broker-requests"), ("team", "access"),
                                            ("vera", "vera-connect"), ("office", "inbox")])
async def test_controls_share_height_and_radius(served, chromium, app, route):
    page, problems = await open_console(chromium, served, 1280, f"#{route}")
    if route == "inbox":  # вкладки — «пилюли», они появляются после загрузки счётчиков
        await window(page, app).locator(".inbox-modes button").nth(2).wait_for()
    controls = window(page, app).locator(f":is({COMMON}):not(.inbox-modes *, .tabs *):visible")
    await controls.first.wait_for()
    shapes = await controls.evaluate_all(
        "all => all.map(e => [Math.round(e.getBoundingClientRect().height), getComputedStyle(e).borderTopLeftRadius])")
    assert shapes and all(shape == [24, "6px"] for shape in shapes), shapes
    assert problems == []
    await page.context.close()


@pytest.mark.parametrize(("app", "route"), [("broker", "pool"), ("broker", "queues"), ("vera", "vera-events"),
                                            ("office", "prompt-proposals")])
async def test_section_titles_and_refresh_look_the_same(served, chromium, app, route):
    page, _ = await open_console(chromium, served, 1280, f"#{route}")
    title = window(page, app).locator(":is(h1, .bq-bar h2):visible").first
    await title.wait_for()
    assert await title.evaluate("e => getComputedStyle(e).fontSize") == "22px"
    words = window(page, app).locator("button:visible", has_text=re.compile("^Обновить$"))
    assert await words.count() == 0  # обновление — значок, подпись остаётся для мыши и диктора
    await page.context.close()


async def test_stacked_sort_buttons_do_not_overlap(served, chromium):
    page, _ = await open_console(chromium, served, 375, "#broker-requests")
    buttons = window(page, "broker").locator("thead .breq-sort")
    await buttons.first.wait_for()
    boxes = await buttons.evaluate_all(
        "all => all.map(e => e.getBoundingClientRect()).map(r => [r.left, r.top, r.right, r.bottom])")
    assert not [(a, b) for i, a in enumerate(boxes) for b in boxes[i + 1:]
                if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]], boxes
    await page.context.close()


@pytest.mark.parametrize(("route", "host", "tag", "attrs"), [
    ("tasks", ".kcol[data-column=waiting] .kcol-head", "span", {"class": "count"}),
    ("tasks", ".kcol[data-column=waiting] .kcol-head", "span", {"class": "status tone-wait"}),
    ("inbox", ".inbox-modes", "span", {"class": "inbox-stage", "data-tone": "until"}),
])
async def test_waiting_text_is_readable_in_light(served, chromium, route, host, tag, attrs):
    page, _ = await open_console(chromium, served, 1280, f"#{route}")
    await page.evaluate("localStorage.setItem('vera-os.dark', 'false')")
    await page.reload()
    await page.locator("body:not(.dark)").wait_for()
    await window(page, "office").locator(host).first.wait_for(state="attached")
    ratio = await page.evaluate("""([host, tag, attrs]) => {
      const box = document.querySelector(`.win.front ${host}`);
      const el = box.appendChild(document.createElement(tag));
      for (const [name, value] of Object.entries(attrs)) el.setAttribute(name, value);
      el.textContent = "12";
      const light = color => color.match(/[0-9.]+/g).slice(0, 3).map(v => v / 255)
        .map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
        .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
      // Самый тёмный фон стекла, на котором замечен слабый текст.
      return (light("rgb(192, 192, 192)") + .05) / (light(getComputedStyle(el).color) + .05);
    }""", [host, tag, attrs])
    assert ratio >= 4.5, ratio
    await page.context.close()


async def test_narrow_chains_header_wraps_instead_of_overflowing(served, chromium, monkeypatch):
    monkeypatch.setitem(WIDTHS, 320, 700)
    page, _ = await open_console(chromium, served, 320, "#queues")
    view = page.locator(".bq-wrap").first
    await view.locator(".bq-bar h2").wait_for()
    # На сервере сборки шрифт шире, чем на ноутбуке: задаём запас разрядкой.
    await view.evaluate("e => e.querySelectorAll('.bq-bar *').forEach(n => n.style.letterSpacing = '.12em')")
    assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    await page.context.close()


async def test_touch_keeps_large_targets(served, chromium):
    context = await chromium.new_context(viewport={"width": 375, "height": 740}, has_touch=True, is_mobile=True,
                                         reduced_motion="reduce")
    page, _ = await open_console(chromium, served, 375, "#broker-requests")
    cookies = await page.context.cookies()
    await page.context.close()
    await context.add_cookies(cookies)
    page = await context.new_page()
    await page.goto(f"{served}/console/#broker-requests")
    header = window(page, "broker").get_by_role("table", name="Запросы Брокера").get_by_role("button", name="Время", exact=True)
    await header.click()
    assert (await header.bounding_box())["height"] >= 44
    apply = page.get_by_role("dialog", name="Время").get_by_role("button", name="Применить")
    await apply.wait_for()
    assert (await apply.bounding_box())["height"] >= 44
    await context.close()
