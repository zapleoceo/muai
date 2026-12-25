"""Статика пульта: адрес с отпечатком сборки хранится год, прежние адреса живы, новая сборка меняет адрес."""
import re
import shutil

import pytest
import test_console_browser as browser
from console_kit import console_app, console_token
from dashboard.console import pages, session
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
    assert now.status_code == plain.status_code == other.status_code == 200
    assert now.content == plain.content == other.content
    assert (now.headers["cache-control"], again.status_code, again.headers["cache-control"]) == (YEAR, 304, YEAR)
    # вкладка прежней сборки получает нынешний файл, запомнить его под чужим адресом навсегда нельзя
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
    for page in (pages.shell_page(), pages.login_page(), pages.callback_page(), pages.static_page("family-public.html")):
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
