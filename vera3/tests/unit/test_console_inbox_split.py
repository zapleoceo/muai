"""Экран «Входящие» разделён на модули без изменения поведения: границы модулей, внешние функции, таймер, набранный текст."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from console_kit import console_app
from dashboard.console import pages
from httpx import ASGITransport, AsyncClient
from test_inbox_browser import INBOX_REQUESTS, payload

served = browser.served
chromium = browser.chromium

VIEWS = pages.STATIC_DIR / "js" / "views"
#: Модуль -> внешние функции. Остальные модули «Входящих» (item, questions, recovery, rules, ...) не менялись.
EXPORTS = {
    "inbox.js": ["inboxView"],
    "inbox-state.js": ["ROW", "UNDECIDED", "div", "button", "createState", "undecided", "matches", "slaText", "titleMap"],
    "inbox-parts.js": ["buildScreen"],
    "inbox-actions.js": ["rowActions"],
    "inbox-filters.js": ["filterControls"],
    "inbox-draw.js": ["drawing"],
    "inbox-read.js": ["reading"],
}
EXPORT = re.compile(r"^export (?:async )?(?:function|const) (\w+)", re.MULTILINE)
LOCAL = re.compile(r'from "\./(inbox[\w-]*\.js)"')


def _text(name: str) -> str:
    return (VIEWS / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", EXPORTS)
def test_module_is_small_and_exports_only_its_own_functions(name):
    assert len(_text(name).splitlines()) <= 200
    assert EXPORT.findall(_text(name)) == EXPORTS[name]


def test_no_import_cycles_among_inbox_modules():
    graph = {path.name: set(LOCAL.findall(path.read_text(encoding="utf-8"))) for path in VIEWS.glob("inbox*.js")}
    assert set(EXPORTS) <= set(graph)

    def walk(name: str, trail: tuple[str, ...]) -> None:
        assert name not in trail, " -> ".join([*trail, name])
        for nxt in graph[name]:
            walk(nxt, (*trail, name))

    for name in graph:
        walk(name, ())


def test_mutable_state_lives_in_one_module_and_there_is_one_timer_and_one_scroll_listener():
    texts = {name: _text(name) for name in EXPORTS}
    assert [name for name, text in texts.items() if re.search(r"\blet\b", text)] == []  # изменяемое только в объекте createState
    assert "createState" in texts["inbox-state.js"] and "fresh: new Set()" in texts["inbox-state.js"]
    assert sum(text.count("setTimeout(") for text in texts.values()) == 1
    assert sum(text.count('addEventListener("scroll"') for text in texts.values()) == 1
    assert sum(text.count("store.define(") for text in texts.values()) == 1


@pytest.mark.asyncio
async def test_every_module_is_served_with_the_build_address():
    async with AsyncClient(transport=ASGITransport(app=console_app()), base_url="http://t") as client:
        for name in EXPORTS:
            got = await client.get(f"/console/static/{pages.STATIC_VERSION}/js/views/{name}")
            assert got.status_code == 200 and got.content == (VIEWS / name).read_bytes(), name


def _answer():
    async def inbox(route):
        counts = {**payload(None, False)["counts"], "undecided": 2}
        await route.fulfill(json={**payload(None, False), "counts": counts})
    return inbox


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1280])
async def test_public_functions_buttons_and_typed_text_survive_refresh(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(), "url": served}])
    queries: list[str] = []

    async def inbox(route):
        queries.append(route.request.url)
        await _answer()(route)

    await context.route(INBOX_REQUESTS, inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(7000)
    problems: list[str] = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    await page.goto(f"{served}/console/#inbox")
    view = browser.view(page, "inbox")
    await view.locator(".inbox-item").wait_for()
    # Внешние функции прежние: модуль отдаёт одну `inboxView`, а экран — `refresh`, `aim`, `destroy`.
    assert await page.evaluate("""async () => Object.keys(await import('./static/js/views/inbox.js'))""") == ["inboxView"]
    # Кнопки сверены с разметкой `inbox-parts.js` / `drawWaiting`: заголовок, панель режимов, строка поиска.
    names = """root => ["header", "toolbar", "search"].map(part =>
        [...root.querySelectorAll(`.inbox-${part} button`)].map(b => b.textContent.trim()))"""
    assert await view.evaluate(names) == [
        ["Новая задача"],
        ["Ждут решения · 2", "Лента", "История", "Ждёт меня", "Открыть доску задач"],
        ["Фильтры", ""],
    ]
    # Набранный текст переживает обновление.
    search = view.get_by_role("searchbox")
    async with page.expect_response(lambda r: "q=" in r.url and "/api/inbox" in r.url):
        await search.fill("запрос")
    await view.get_by_role("button", name="Лента", exact=True).click()
    async with page.expect_response(INBOX_REQUESTS):
        await page.get_by_role("button", name="Обновить раздел").click()
    assert await search.input_value() == "запрос"
    assert not problems
    await context.close()


@pytest.mark.asyncio
async def test_search_timer_is_one_and_window_close_removes_the_recovery_box(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280, "#inbox")
    # Адрес пишется в момент вызова fetch: проверка не зависит от того, когда запрос дойдёт до теста.
    await page.add_init_script("""window.searches = [];
        const plain = window.fetch;
        window.fetch = (url, ...rest) => {
          if (/[?&]q=[^&]/.test(String(url))) window.searches.push(String(url));
          return plain(url, ...rest);
        };""")
    await page.clock.install()
    await page.route(INBOX_REQUESTS, _answer())
    await page.reload()
    view = browser.view(page, "inbox")
    await view.locator(".inbox-item").wait_for()
    # Часы стоят: время идёт только по fast_forward, скорость машины на отсчёт не влияет.
    await page.clock.pause_at(await page.evaluate("Date.now() + 10000"))
    search = view.get_by_role("searchbox")
    await search.press_sequentially("a")
    await page.clock.fast_forward(200)
    await search.press_sequentially("b")  # второй ввод начинает отсчёт 280 мс заново
    await page.clock.fast_forward(270)
    assert await page.evaluate("window.searches") == []
    async with page.expect_response(lambda r: "q=ab" in r.url and "/api/inbox" in r.url):
        await page.clock.fast_forward(20)
    assert len(await page.evaluate("window.searches")) == 1
    await page.clock.resume()
    await browser.window(page, "office").get_by_role("button", name="Закрыть", exact=True).click()
    await browser.window(page, "office").wait_for(state="detached")
    assert await page.locator(".inbox-recovery").count() == 0
    assert not errors
    await page.context.close()
