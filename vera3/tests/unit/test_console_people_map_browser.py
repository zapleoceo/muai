"""Карта людей в настоящем Chromium на выдуманной сети из 1170 человек: мышь, палец, клавиатура, поиск, возврат."""
# ruff: noqa: F811
from __future__ import annotations

import asyncio
import re

import httpx
import people_map_kit as kit
import pytest
from dashboard.console import session
from test_console_browser import (  # noqa: F401
    chromium,
    console_token,
    go,
    no_sideways_scroll,
    open_console,
    served,
    shot,
    window,
)

pytestmark = pytest.mark.asyncio
#: Где на экране человек: та же раскладка, что у карты, и камера из data-атрибутов.
WHERE = """async ([people, other, id]) => {
  const { orbitLayout } = await import('/console/static/js/views/vera-map-layout.js');
  const area = document.querySelector('.vera-map-viewport'), at = orbitLayout(people, other).places.get(id);
  const { scale, x, y } = area.dataset, box = area.getBoundingClientRect();
  return [box.x + box.width / 2 + Number(x) + at.x * scale, box.y + box.height / 2 + Number(y) + at.y * scale];
}"""


async def serve_people(page, data, held: dict[str, asyncio.Event] | None = None, broken: list[str] | None = None,
                       merged: list[int] | None = None) -> list[str]:
    """Подменяет ответы карты, карточки и поиска; возвращает список запрошенных центров.

    `held` — центры, чей ответ ждёт отмашки («» — владелец), `broken` — центры, чей ближайший ответ — ошибка,
    `merged` — люди, чьи карточки объединили с другими: сервер их больше не знает."""
    by_id, centers = {p["id"]: p for p in data["people"]}, []

    async def answer(route):
        url = httpx.URL(route.request.url)
        rest = url.path.partition("/api/vera/people/")[2]
        if rest == "map":
            center = url.params.get("center")
            centers.append(center or "")
            if gate := (held or {}).get(center or ""):
                await gate.wait()
            if broken and (center or "") in broken:
                broken.remove(center or "")
                await route.fulfill(status=503, json={"detail": "Карта временно недоступна"})
                return
            if center and int(center) in (merged or []):
                await route.fulfill(status=404, json={"detail": "Человек не найден"})
                return
            await route.fulfill(json=kit.neighbour_map(by_id[int(center)], data) if center else data)
        elif rest == "search":
            wanted = url.params["q"].lower()
            await route.fulfill(json={"people": [p for p in data["people"] if wanted in p["name"].lower()][:8]})
        elif rest.endswith("/avatar"):
            hue = int(rest.split("/")[0]) * 47 % 360
            await route.fulfill(content_type="image/svg+xml", body=(
                '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
                f'<rect width="64" height="64" fill="hsl({hue} 45% 62%)"/><circle cx="32" cy="25" r="11" fill="#fff"/>'
                '<path d="M10 64q4-24 22-24t22 24" fill="#fff"/></svg>'))
        else:
            await route.fulfill(json=kit.person_card(by_id[int(rest)], data))

    await page.route("**/console/api/vera/people/**", answer)
    return centers


async def open_map(chromium, served, width, held=None, broken=None, merged=None):
    data = kit.people_map()
    page, problems = await open_console(chromium, served, width)
    centers = await serve_people(page, data, held, broken, merged)
    await go(page, "vera", "vera-people")
    view = window(page, "vera").locator("[data-view='vera-people']")
    await still(page)
    return page, view, data, centers, problems


async def still(page) -> None:
    await page.locator(".vera-map-viewport[data-still=yes]").wait_for()


async def where(page, data, person_id):
    other = next(i for i, c in enumerate(data["circles"]) if c["other"])
    people = [{k: p[k] for k in ("id", "ring", "circle")} for p in data["people"]]
    return await page.evaluate(WHERE, [people, other, person_id])


@pytest.mark.parametrize("width", [375, 768, 1280])
async def test_map_answers_who_is_close_and_from_where(served, chromium, width):
    page, view, data, _, problems = await open_map(chromium, served, width)
    area = view.locator(".vera-map-viewport")
    assert int(await area.get_attribute("data-people")) == len(data["people"])
    assert int(await area.get_attribute("data-named")) >= 5
    assert await view.locator(".vera-map-chip").count() == len(data["circles"])
    await view.get_by_role("heading", name="Ближе всех по общению").wait_for()
    await view.locator(".vera-map-near", has_text=data["people"][0]["name"]).first.wait_for()
    await view.get_by_text("Это расчёт, а не оценка отношений").wait_for()
    assert await no_sideways_scroll(page)
    content = window(page, "vera").locator(".content")
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"people-map-{width}")
    assert problems == []


async def test_click_neighbour_and_return(served, chromium):
    page, view, data, centers, problems = await open_map(chromium, served, 1280)
    person = data["people"][3]
    x, y = await where(page, data, person["id"])
    await page.mouse.move(x, y)
    await view.locator(".vera-map-tip").get_by_text(person["name"]).wait_for()
    await page.mouse.click(x, y)
    await view.get_by_role("heading", name=person["name"]).wait_for()
    await view.get_by_text("Последний раз").first.wait_for()
    await shot(page, "people-map-selected")
    links = kit.person_card(person, data)["connections"]
    await view.get_by_role("button", name=links[0]["other_name"], exact=True).click()
    await view.get_by_role("heading", name=links[0]["other_name"]).wait_for()
    assert centers == [""]
    await view.get_by_role("button", name="Показать круги общения").click()
    await view.get_by_role("heading", name=links[0]["other_name"], level=1).wait_for()
    assert centers == ["", str(links[0]["other_id"])]
    await still(page)
    for name in (links[0]["other_name"], person["name"]):
        await view.get_by_role("button", name="Назад", exact=True).click()
        await view.get_by_role("heading", name=name, level=2).wait_for()
    await view.get_by_role("button", name="Назад", exact=True).click()
    await view.get_by_role("heading", name="Ближе всех по общению").wait_for()
    assert await view.get_by_role("button", name="Назад", exact=True).is_hidden()
    assert problems == []


async def test_keyboard_walks_opens_and_returns(served, chromium):
    page, view, data, centers, problems = await open_map(chromium, served, 1280)
    area = view.get_by_role("application", name="Карта людей")
    await area.focus()
    await page.keyboard.press("ArrowRight")
    spoken = view.locator(".vera-map-stage [role=status]")
    first = (await spoken.inner_text()).split(".")[0]
    assert first in {p["name"] for p in data["people"]}
    await page.keyboard.press("ArrowRight")
    second = (await spoken.inner_text()).split(".")[0]
    assert second != first
    await page.keyboard.press("Enter")
    await view.get_by_role("heading", name=second, level=2).wait_for()
    await page.keyboard.press("Shift+Enter")
    await view.get_by_role("heading", name=second, level=1).wait_for()
    await page.keyboard.press("Escape")
    await page.keyboard.press("Escape")
    await view.get_by_role("heading", name="Ближе всех по общению").wait_for()
    assert await window(page, "vera").is_visible() and len(centers) == 3
    await page.keyboard.press("0")  # показ выбранного мог приблизить карту: отсчёт — от всей карты
    await still(page)
    before = float(await area.get_attribute("data-scale"))
    await page.keyboard.press("+")
    await page.wait_for_function("k => Number(document.querySelector('.vera-map-viewport').dataset.scale) > k * 1.3",
                                 arg=before)
    await page.keyboard.press("0")
    await page.wait_for_function("k => Math.abs(document.querySelector('.vera-map-viewport').dataset.scale - k) < .01",
                                 arg=before)
    assert problems == []


async def choose(page, view, data, index) -> dict:
    person = data["people"][index]
    await view.get_by_label("Найти человека").fill(person["name"])
    await view.locator(".vera-map-matches button").first.wait_for()
    await view.get_by_label("Найти человека").press("Enter")
    await view.get_by_role("heading", name=person["name"], level=2).wait_for()
    return person


async def owner_map_is_whole(page, view, data) -> None:
    """Под заголовком «Люди» лежит карта владельца, а не соседа."""
    await view.get_by_role("heading", name="Люди", level=1, exact=True).wait_for()
    await view.locator(f".vera-map-viewport[data-people='{len(data['people'])}'][data-still=yes]").wait_for()
    assert await view.get_by_role("button", name="Мои люди").is_hidden()


@pytest.mark.parametrize("by", ["button", "key"])
async def test_two_quick_steps_back_while_the_map_is_on_its_way(served, chromium, by):
    held: dict[str, asyncio.Event] = {}
    page, view, data, centers, problems = await open_map(chromium, served, 1280, held)
    person = await choose(page, view, data, 3)
    await view.get_by_role("button", name="Показать круги общения").click()
    await view.get_by_role("heading", name=person["name"], level=1).wait_for()
    held[""] = asyncio.Event()
    back = view.get_by_role("button", name="Назад", exact=True)
    if by == "key":
        await view.locator(".vera-map-viewport").focus()
    for _ in range(2):
        await (back.click() if by == "button" else page.keyboard.press("Escape"))
    await view.get_by_text("Загрузка…").first.wait_for()
    held[""].set()
    await view.get_by_role("heading", name="Ближе всех по общению").wait_for()
    await owner_map_is_whole(page, view, data)
    assert await back.is_hidden() and centers == ["", str(person["id"]), ""]
    assert problems == []


async def test_late_answer_does_not_replace_the_newer_step(served, chromium):
    held: dict[str, asyncio.Event] = {}
    page, view, data, _, problems = await open_map(chromium, served, 1280, held)
    slow = await choose(page, view, data, 3)
    late = held[str(slow["id"])] = asyncio.Event()
    around, back = (view.get_by_role("button", name=name, exact=True) for name in ("Показать круги общения", "Назад"))
    for _ in range(3):  # вперёд и сразу назад: карта владельца остаётся на месте
        await around.click()
        await back.click()
    await owner_map_is_whole(page, view, data)
    await view.get_by_role("heading", name=slow["name"], level=2).wait_for()
    await around.click()
    quick = await choose(page, view, data, 5)
    await around.click()
    await view.get_by_role("heading", name=quick["name"], level=1).wait_for()
    async with page.expect_response(lambda r: r.url.endswith(f"center={slow['id']}")):
        late.set()
    await page.wait_for_timeout(300)
    assert await view.get_by_role("heading", level=1).inner_text() == quick["name"]
    shown = len(kit.neighbour_map(quick, data)["people"])
    assert int(await view.locator(".vera-map-viewport").get_attribute("data-people")) == shown
    await back.click()
    await view.get_by_role("heading", name=quick["name"], level=2).wait_for()
    await owner_map_is_whole(page, view, data)
    assert problems == []


async def test_failed_step_keeps_the_map_and_can_be_repeated(served, chromium):
    broken: list[str] = []
    page, view, data, centers, _ = await open_map(chromium, served, 1280, broken=broken)
    person = await choose(page, view, data, 3)
    around = view.get_by_role("button", name="Показать круги общения")
    broken.append(str(person["id"]))
    await around.click()
    await view.get_by_text("Карта временно недоступна").wait_for()
    await owner_map_is_whole(page, view, data)
    await around.click()
    await view.get_by_role("heading", name=person["name"], level=1).wait_for()
    broken.append("")
    back = view.get_by_role("button", name="Назад", exact=True)
    await back.click()
    await view.get_by_text("Карта временно недоступна").wait_for()
    assert await view.get_by_role("heading", level=1).inner_text() == person["name"]
    await back.click()
    await owner_map_is_whole(page, view, data)
    await view.get_by_role("heading", name=person["name"], level=2).wait_for()
    assert centers == ["", str(person["id"]), str(person["id"]), "", ""]


async def test_first_load_failure_is_repeated_by_refresh(served, chromium):
    data = kit.people_map()
    page, _ = await open_console(chromium, served, 1280)
    await serve_people(page, data, broken=[""])
    await go(page, "vera", "vera-people")
    view = window(page, "vera").locator("[data-view='vera-people']")
    await view.get_by_text("Карта временно недоступна").wait_for()
    await window(page, "vera").get_by_role("button", name="Обновить раздел", exact=True).click()
    await owner_map_is_whole(page, view, data)


def merge_away(person, data, merged) -> None:
    merged.append(person["id"])
    data["people"].remove(person)


async def test_back_passes_a_merged_person_at_the_first_press(served, chromium):
    merged: list[int] = []
    page, view, data, centers, _ = await open_map(chromium, served, 1280, merged=merged)
    around, back = (view.get_by_role("button", name=name, exact=True) for name in ("Показать круги общения", "Назад"))
    first = data["people"][3]
    neighbour = kit.neighbour_map(first, data)["people"][0]["id"]
    for index in (3, next(i for i, p in enumerate(data["people"]) if p["id"] == neighbour)):
        person = await choose(page, view, data, index)
        await around.click()
        await view.get_by_role("heading", name=person["name"], level=1).wait_for()
    merge_away(first, data, merged)
    await back.click()  # позади второго человека только шаги первого, которого больше нет
    await owner_map_is_whole(page, view, data)
    await view.get_by_role("heading", name="Ближе всех по общению").wait_for()
    assert await back.is_hidden() and centers[-2:] == [str(first["id"]), ""]


async def test_merged_centre_returns_to_the_owner(served, chromium):
    merged: list[int] = []
    page, view, data, centers, _ = await open_map(chromium, served, 1280, merged=merged)
    person = await choose(page, view, data, 3)
    await view.get_by_role("button", name="Показать круги общения").click()
    await view.get_by_role("heading", name=person["name"], level=1).wait_for()
    merge_away(person, data, merged)
    await window(page, "vera").get_by_role("button", name="Обновить раздел", exact=True).click()
    await owner_map_is_whole(page, view, data)
    await view.get_by_role("heading", name="Ближе всех по общению").wait_for()
    assert await view.get_by_role("button", name="Назад", exact=True).is_hidden()
    assert centers == ["", str(person["id"]), str(person["id"]), ""]


async def test_closed_window_lets_the_map_go(served, chromium):
    page, view, _, _, problems = await open_map(chromium, served, 1280)
    redraws = """async () => {
      const area = window.closedMap ??= document.querySelector('.vera-map-viewport');
      let count = 0;
      const seen = new MutationObserver(records => { count += records.length; });
      seen.observe(area, { attributes: true });
      const frame = () => new Promise(requestAnimationFrame);
      for (const step of ['add', 'remove']) {
        document.body.classList[step]('theme-probe');
        for (let i = 0; i < 4; i++) await frame();
      }
      seen.disconnect();
      return count;
    }"""
    assert await page.evaluate(redraws) > 0
    await window(page, "vera").get_by_role("button", name="Закрыть", exact=True).click()
    await view.wait_for(state="detached")
    assert await page.evaluate(redraws) == 0
    assert problems == []


async def test_search_circle_period_and_wheel(served, chromium):
    page, view, data, _, problems = await open_map(chromium, served, 1280)
    area, person = view.locator(".vera-map-viewport"), data["people"][400]
    query = view.get_by_label("Найти человека")
    await query.fill(person["name"])
    await view.locator(".vera-map-matches button").first.wait_for()
    await query.press("Enter")
    await view.get_by_role("heading", name=person["name"]).wait_for()
    await still(page)
    x, y = await where(page, data, person["id"])
    box = await area.bounding_box()
    assert box["x"] < x < box["x"] + box["width"] and box["y"] < y < box["y"] + box["height"]
    chip = view.get_by_role("group", name="Круги общения").get_by_role("button", name=re.compile("Академия"))
    await chip.click()
    await view.get_by_role("heading", name="Академия").wait_for()
    await still(page)
    assert int(await area.get_attribute("data-people")) == data["circles"][2]["count"]
    await shot(page, "people-map-circle")
    await chip.click()
    await still(page)
    await view.get_by_role("button", name="За месяц").click()
    await view.get_by_role("button", name="За месяц", pressed=True).wait_for()
    scale = float(await area.get_attribute("data-scale"))
    await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    await page.mouse.wheel(0, -400)
    await page.wait_for_function("k => Number(document.querySelector('.vera-map-viewport').dataset.scale) > k", arg=scale)
    assert problems == []


async def test_finger_taps_and_pinches(served, chromium):
    context = await chromium.new_context(viewport={"width": 375, "height": 740}, has_touch=True, is_mobile=True,
                                         reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    page, data = await context.new_page(), kit.people_map()
    await serve_people(page, data)
    await page.goto(f"{served}/console/#vera-people")
    await still(page)
    area, person = page.locator(".vera-map-viewport"), data["people"][1]
    await area.scroll_into_view_if_needed()
    scale = float(await area.get_attribute("data-scale"))
    x, y = await where(page, data, person["id"])
    await page.touchscreen.tap(x, y)
    await page.get_by_role("heading", name=person["name"]).wait_for()
    await area.scroll_into_view_if_needed()
    box = await area.bounding_box()
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    touch = await context.new_cdp_session(page)
    for kind, gap in (("touchStart", 30), ("touchMove", 50), ("touchMove", 80), ("touchEnd", 0)):
        points = [{"x": cx - gap, "y": cy, "id": 0}, {"x": cx + gap, "y": cy, "id": 1}] if gap else []
        await touch.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
    await page.wait_for_function("k => Number(document.querySelector('.vera-map-viewport').dataset.scale) > k * 1.5", arg=scale)
    await context.close()


async def test_layout_keeps_everyone_and_circles_never_touch(served, chromium):
    """Раскладка: никто не потерян, кружки соседей не налезают друг на друга."""
    page, _, data, _, _ = await open_map(chromium, served, 1280)
    people = [{k: p[k] for k in ("id", "ring", "circle")} for p in data["people"]]
    result = await page.evaluate("""async ([people, other]) => {
      const { orbitLayout } = await import('/console/static/js/views/vera-map-layout.js');
      const all = [...orbitLayout(people, other).places.values()];
      let worst = Infinity;
      for (let i = 0; i < all.length; i++) for (let j = i + 1; j < all.length; j++) {
        const gap = Math.hypot(all[i].x - all[j].x, all[i].y - all[j].y) - (all[i].size + all[j].size) / 2;
        if (gap < worst) worst = gap;
      }
      const one = orbitLayout([{ id: 1, ring: 4, circle: 0 }], 0);
      return { count: all.length, worst, one: one.places.size, finite: all.every(p => Number.isFinite(p.x + p.y)) };
    }""", [people, 7])
    assert result["count"] == len(people) and result["one"] == 1 and result["finite"]
    assert result["worst"] > 0, result
