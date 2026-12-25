"""Статика пульта: адрес с отпечатком сборки хранится год, прежние адреса живы, новая сборка меняет адрес."""
import re
import shutil

import pytest
import test_console_browser as browser
from console_kit import console_app, console_token
from dashboard.console import headers, mount, pages, session
from httpx import ASGITransport, AsyncClient

chromium = browser.chromium
served = browser.served
YEAR = "public, max-age=31536000, immutable"
BASE = "/console/static/"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["js/main.js", "js/views/finance.js", "css/tokens.css", "img/mark.svg"])
async def test_only_this_build_is_kept_and_older_addresses_still_work(name):
    async with AsyncClient(transport=ASGITransport(app=console_app()), base_url="http://t") as c:
        now, plain, other = [await c.get(BASE + build + name) for build in (pages.STATIC_VERSION + "/", "", "0123456789ab/")]
        again = await c.get(str(now.url), headers={"if-none-match": now.headers["etag"]})
        missing = await c.get(f"{BASE}{pages.STATIC_VERSION}/js/none.js")
    assert now.status_code == plain.status_code == 200
    assert now.content == plain.content
    # код чужой сборки не отдаётся: он смешался бы с уже загруженными модулями; картинка безвредна
    assert other.status_code == (200 if name.startswith("img/") else 404)
    assert (now.headers["cache-control"], again.status_code, again.headers["cache-control"]) == (YEAR, 304, YEAR)
    # запомнить файл под чужим адресом навсегда нельзя
    assert plain.headers["cache-control"] == other.headers["cache-control"] == "no-cache"
    assert (missing.status_code, missing.headers["cache-control"]) == (404, "no-cache")


@pytest.mark.asyncio
async def test_a_build_in_the_address_does_not_open_other_folders():
    async with AsyncClient(transport=ASGITransport(app=console_app()), base_url="http://t") as c:
        assert (await c.get(f"{BASE}{pages.STATIC_VERSION}/%2e%2e/%2e%2e/pages.py")).status_code == 404


def test_any_changed_file_gives_a_new_address(tmp_path, monkeypatch):
    copy = tmp_path / "static"
    shutil.copytree(pages.STATIC_DIR, copy)
    monkeypatch.setattr(pages, "STATIC_DIR", copy)
    assert pages._fingerprint() == pages.STATIC_VERSION  # перезапуск и вторая копия той же сборки
    (copy / "img" / "mark.svg").write_text("<svg/>", encoding="utf-8")
    assert pages._fingerprint() != pages.STATIC_VERSION


def test_every_page_links_only_to_this_build():
    for page in (pages.shell_page(), pages.login_page(), pages.callback_page(), pages.refused_page("x"), pages.static_page("family-public.html")):
        links = re.findall(r'(?:src|href)="[^"]*?static/([^/"]+)/', page)
        assert links and set(links) == {pages.STATIC_VERSION}


@pytest.mark.asyncio
async def test_second_opening_asks_for_no_static_at_all(served, chromium):
    plain = await chromium.browser_type.launch()  # подмена запросов в `chromium` выключает кэш браузера
    try:
        page = await plain.new_page()
        await page.context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
        files = """() => performance.getEntriesByType("resource").filter(r => r.name.includes("/static/"))
          .map(r => [new URL(r.name).pathname, r.transferSize])"""

        async def loaded():
            await page.locator("#dock button").first.wait_for()
            await page.wait_for_load_state("networkidle")
            return await page.evaluate(files)

        await page.goto(f"{served}/console/")
        first = await loaded()
        prefix = f"{BASE}{pages.STATIC_VERSION}/"
        assert all(name.startswith(prefix) and size for name, size in first)
        modules = {name.removeprefix(prefix) for name, _ in first if name.endswith(".js")}
        assert modules == {*pages.start_modules(), "js/appearance.js"}  # предзагрузка совпадает с настоящим набором
        await page.goto("about:blank")
        await page.goto(f"{served}/console/")
        assert {size for _, size in await loaded()} == {0}
    finally:
        await plain.close()


@pytest.fixture
def site(tmp_path, monkeypatch):
    """Своя копия статики: её можно «выложить» заново, пока вкладка открыта."""
    copy = tmp_path / "static"
    shutil.copytree(pages.STATIC_DIR, copy)
    for module in (pages, mount):
        monkeypatch.setattr(module, "STATIC_DIR", copy)
    pages.start_modules.cache_clear()
    yield copy
    pages.start_modules.cache_clear()


def _deploy(site, monkeypatch, file, key, *, same_exports):
    """Новая сборка: раздел зовёт новую функцию общего модуля либо обходится прежними, но работает иначе."""
    assert f"js/{file}" not in pages.start_modules() and "js/kit.js" in pages.start_modules()
    with (site / "js" / "kit.js").open("a", encoding="utf-8") as kit:
        kit.write('\nexport const newborn = () => "новая сборка";\n')
    view = site / "js" / file
    head, value = ("", '"новая сборка"') if same_exports else ('import {newborn} from "../kit.js";\n', "newborn()")
    view.write_text(head + view.read_text(encoding="utf-8") + f"\ndocument.documentElement.dataset.{key} = {value};\n", encoding="utf-8")
    monkeypatch.setattr(pages, "STATIC_VERSION", pages._fingerprint())
    monkeypatch.setattr(headers, "_CURRENT", f"{BASE}{pages.STATIC_VERSION}/")
    pages.start_modules.cache_clear()


async def _works(page, section, app):
    """Раздел открыт и показывает своё содержимое, кнопки обновления нет."""
    window = browser.window(page, app)
    shown = {"sla": window.get_by_role("heading", name="Все задачи Офиса по дням"), "usage": window.locator(".br-home")}[section]
    await shown.wait_for()
    assert await window.get_by_role("button", name="Обновить страницу").count() == 0


SECTIONS = [("sla", "views/sla.js", "office"), ("usage", "views/broker.js", "broker")]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_exports", [False, True])
@pytest.mark.parametrize(("section", "file", "app"), SECTIONS)
async def test_a_tab_opened_before_the_release_offers_a_new_page(site, served, chromium, monkeypatch, section, file, app, same_exports):
    page, _ = await browser.open_console(chromium, served, 1280)
    await page.locator("#dock button").first.wait_for()
    old = pages.STATIC_VERSION
    _deploy(site, monkeypatch, file, "build", same_exports=same_exports)
    assert old != pages.STATIC_VERSION
    await page.evaluate("key => { location.hash = key; }", section)
    again = browser.window(page, app).get_by_role("button", name="Обновить страницу")
    await again.wait_for()
    assert await page.evaluate("document.documentElement.dataset.build") is None  # новый раздел поверх прежних модулей не запускался
    await browser.shot(page, f"stale-{section}")
    await again.click()
    await _works(page, section, app)
    assert await page.evaluate("document.documentElement.dataset.build") == "новая сборка"
    assert await page.evaluate("document.querySelector('script[type=module]').src.split('/').at(-3)") == pages.STATIC_VERSION


@pytest.mark.asyncio
@pytest.mark.parametrize(("section", "file", "app"), SECTIONS)
async def test_a_lost_connection_is_repaired_by_a_new_page(served, chromium, section, file, app):
    page, _ = await browser.open_console(chromium, served, 1280)
    await page.locator("#dock button").first.wait_for()
    await page.route(f"**/{file}", lambda route: route.abort())
    await page.evaluate("key => { location.hash = key; }", section)
    again = browser.window(page, app).get_by_role("button", name="Обновить страницу")
    await again.wait_for()
    await page.unroute(f"**/{file}")
    await again.click()
    await _works(page, section, app)
