"""Страница «Коннекторы»: строки одного вида, порядок, карточки Threads и Instagram. Все данные вымышленные."""
from __future__ import annotations

import re
from functools import partial

import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

SEEN = "2026-12-30T09:15:00+00:00"
SOURCES = [
    {"key": "listener", "id": "a1", "title": "Listener · Ноутбук", "name": "Ноутбук", "state": "connected", "trusted": True,
     "os": "Windows 11", "model": "Demo 14", "client": "0.1.4", "last_seen": SEEN},
    {"key": "slack", "title": "Slack", "state": "connected", "active": 1, "usable": 1, "connect": "/sources/slack", "disconnect": True},
    {"key": "gmail", "title": "Gmail", "state": "partial", "active": 5, "usable": 4, "connect": "/sources/gmail/connect",
     "disconnect": True, "last_seen": SEEN, "mailboxes": [
         {"id": n, "name": f"box{n}@example.test", "state": "expired" if n == 2 else "connected", "reconnect": n != 5,
          "work": n == 5, "can_mark": n == 1} for n in range(1, 6)]},
    {"key": "telegram", "title": "Telegram", "state": "connected", "active": 2, "usable": 2, "connect": "/sources/telegram/connect",
     "accounts": [{"id": n, "name": name, "state": "connected", "active": True, "revision": "a" * 24}
                  for n, name in (("primary", "Основной"), ("spare", "Запасной"))]},
    {"key": "whatsapp", "title": "WhatsApp", "state": "connected", "linked": True, "server": True, "accounts": [
        {"id": "primary", "name": "Основной", "state": "connected", "linked": True, "revision": "a" * 24, "server": True,
         "delivered": 120, "pending": 0}]},
    {"key": "zalo_personal", "title": "Личный Zalo", "server": True, "state": "replaced", "linked": True, "delivered": 9, "pending": 0},
    {"key": "zalo", "title": "Zalo", "state": "stale", "version": 1, "ready": True, "stored": True, "personal": "separate",
     "last_seen": SEEN},
]


def server(ident: str, title: str, state: str = "ok", tools: int | None = 12, **extra) -> dict:
    return {"id": ident, "title": title, "state": state, "tools": tools, "enabled": True, "login": False, "error": "",
            "checked_at": SEEN, "last_ok_at": SEEN, **extra}


HUB = [
    {"id": "own", "title": "Личные", "connectors": [
        server("vera/memory", "Память", tools=30), server("vera/threads", "Threads", tools=6),
        server("vera/instagram", "Instagram", tools=9), server("personal/google", "Google Календарь", tools=4)]},
    {"id": "work", "title": "Работа", "connectors": [
        server("work/github", "GitHub", tools=42), server("work/docs", "Документы", "off", None, enabled=False),
        server("work/tracker", "Трекер задач", "no_secret", None, login=True, error="нужно войти заново"),
        server("work/search", "Поиск по сайтам", "down", None, error="нет ответа (timeout)"),
        server("work/new", "Новый сервер", "pending", None, checked_at=None, last_ok_at=None)]},
]
ADMIN = {"projects": [{"key": "vera", "title": "Vera"}], "agents": [
    {"id": n, "name": f"agent-{n}", "enabled": True, "token_prefix": f"vhub_{n}abc"} for n in (1, 2, 3)],
    "upstreams": [{"id": n, "project": item["id"].split("/")[0], "slug": item["id"].split("/")[1], "personal_hub": True,
                   "title": item["title"], "enabled": item["enabled"], "state": item["state"], "login": item["login"],
                   "auth_kind": "oauth" if item["login"] else "none"}
                  for n, item in enumerate((row for group in HUB for row in group["connectors"]), 1)]}
POSTS = [{"text": text, "permalink": f"https://www.threads.net/@demo/post/{n}", "insights": {"data": [
    {"name": name, "values": [{"value": value * n}]} for name, value in
    (("views", 340), ("likes", 12), ("replies", 3), ("reposts", 1))]}}
    for n, text in enumerate(("Первый тестовый пост о том, как устроен день.", "Второй пост: короткая заметка.", "Третий пост."), 1)]


async def answer(body, route) -> None:
    await route.fulfill(json=body)


async def open_page(chromium, served, width: int, *, dark: bool = True, fragment: str = "connectors", **answers):
    page, errors = await browser.open_console(chromium, served, width)
    await page.evaluate("dark => localStorage.setItem('vera-os.dark', JSON.stringify(dark))", dark)
    replies = {
        r"/api/connectors$": SOURCES, r"/threads/status$": {"configured": True, "connected": True, "expires_at": 1803859200},
        r"/threads/probe$": {"profile": {"username": "demo_owner"}, "posts": POSTS},
        r"/api/connectors/instagram$": {"state": "expired", "linked": False, "hint": "Войдите в Instagram заново в Пульте."},
        r"/api/hub/status$": {"total": 9, "ok": 6, "down": 1, "pending": 1, "not_connected": 1, "categories": HUB},
        r"/api/vera/hub/admin$": ADMIN, r"/api/dot-subscription$": {"expires_at": "2027-01-10T10:00:00Z"},
        r"/api/duet-wake$": {"connected": True, "source": "console", "saved_at": SEEN},
        r"/api/cloud-pickup$": {"connected": False, "source": None},
        r"/api/sites/cloudflare$": {"source": "console", "verified_at": SEEN, "server_fallback": False}, **answers}
    for pattern, body in replies.items():
        await page.route(re.compile(pattern), partial(answer, body))
    await page.goto(f"{served}/console/#{fragment}")
    await page.reload()
    return page, errors, browser.view(page, "connectors"), browser.window(page, "office").locator(".inspector")


async def keys(rows) -> list[str]:
    return await rows.evaluate_all("rows => rows.map(row => row.dataset.key)")


@pytest.mark.parametrize("dark", [True, False])
@pytest.mark.parametrize("width", [320, 375, 768, 1280])
async def test_rows_share_one_look_and_trouble_comes_first(served, chromium, monkeypatch, width, dark):
    monkeypatch.setitem(browser.WIDTHS, width, {320: 680, 768: 1000}.get(width, browser.WIDTHS.get(width)))
    page, errors, screen, panel = await open_page(chromium, served, width, dark=dark)
    theme = "dark" if dark else "light"
    try:
        accounts = screen.get_by_role("list", name="Мои аккаунты").locator(".cn-row")
        await expect(accounts).to_have_count(10)
        await expect(screen.locator("[data-key='work/github']")).to_be_visible()
        assert set((await keys(accounts))[:2]) == {"instagram", "gmail"}
        tools = await keys(screen.locator(".cn-tools .cn-row"))
        assert tools[:3] == ["work/tracker", "work/search", "work/new"] and len(tools) == 6
        assert "personal/google" not in tools, "сервер Google стоит в карточке Gmail"
        await expect(screen.locator("[data-key='gmail']")).to_contain_text("4 из 5 ящиков")
        await expect(screen.locator("[data-key='vera/memory']")).to_contain_text("30 инструментов")
        # Кнопка на строке только там, где нужен владелец.
        assert await screen.locator(".cn-row > :is(a, button.plain)").evaluate_all(
            "nodes => nodes.map(node => node.getAttribute('aria-label'))") == [
                "Войти: Instagram", "Войти: Gmail", "Войти: Трекер задач"]
        await browser.shot(page, f"list-{width}-{theme}")
        service = screen.get_by_role("list", name="Служебное")
        await expect(service).to_be_hidden()
        await screen.get_by_text("Служебное", exact=True).click()
        assert await keys(service.locator(".cn-row")) == [
            "duet-wake", "duet-dot", "cloud-pickup", "clients", "hublog"]
        heights = await screen.locator(".cn-row:visible").evaluate_all("rows => rows.map(row => Math.round(row.offsetHeight))")
        assert len(set(heights)) <= 2 and max(heights) - min(heights) <= 1, heights
        assert not await screen.locator(".primary").count()
        assert await screen.evaluate("""node => [...node.querySelectorAll('button, a, input')]
            .every(el => (el.getAttribute('aria-label') || el.textContent).trim())""")
        assert await browser.no_sideways_scroll(page) and await screen.evaluate("el => el.scrollWidth <= el.clientWidth")
        clipped = await screen.locator(".cn-open > :is(b, small)").evaluate_all(
            "nodes => nodes.filter(node => node.scrollWidth > node.clientWidth).map(node => node.textContent)")
        assert width == 320 or not clipped, clipped
        await service.scroll_into_view_if_needed()
        await browser.shot(page, f"service-{width}-{theme}")

        for key in ("gmail", "listener-a1", "telegram", "whatsapp", "zalo", "zalo_personal", "work/tracker", "sites", "clients"):
            if width < 1000 and await panel.is_visible():
                await panel.get_by_role("button", name="Закрыть карточку").click()
            await screen.locator(f"[data-key='{key}'] .cn-open").click()
            await expect(panel.locator(f"[data-connector='{key}']")).to_be_visible()
            assert await panel.locator(".primary:visible").count() <= 1, key
            state = screen.locator(f"[data-key='{key}'] .cn-status")
            if key not in ("sites", "clients"):
                assert await panel.locator(".cn-status").first.inner_text() == await state.text_content(), key
            assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth"), key
            await browser.shot(page, f"panel-{key.replace('/', '-')}-{width}-{theme}")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("dark", [True, False])
@pytest.mark.parametrize("width", [375, 1280])
async def test_threads_card_hides_the_key_and_names_the_numbers(served, chromium, width, dark):
    page, errors, screen, panel = await open_page(chromium, served, width, dark=dark)
    theme = "dark" if dark else "light"
    try:
        # Сервер Threads не повторяет аккаунт отдельной строкой.
        await expect(screen.locator("[data-key='work/github']")).to_be_visible()
        assert not await screen.locator("[data-key='vera/threads'], [data-key='vera/instagram']").count()
        await screen.locator("[data-key='threads'] .cn-open").click()
        key = panel.get_by_label("Секретный ключ Threads")
        await expect(key).to_be_hidden()
        assert not await panel.locator(".primary:visible").count()
        # Один статус и одна проверка; сервер агентов ждёт под «Подробнее».
        assert await panel.locator(".cn-status:visible").count() == 1
        assert await panel.get_by_role("button", name=re.compile("Проверить")).locator("visible=true").count() == 1
        await expect(panel.get_by_role("heading", name="Сервер для агентов")).to_be_hidden()
        await browser.shot(page, f"threads-{width}-{theme}")
        await panel.get_by_role("button", name="Проверить", exact=True).click()
        await expect(panel.locator(".cn-post")).to_have_count(3)
        await expect(panel.locator(".cn-post").first).to_contain_text(re.compile("Просмотры.*340.*Лайки.*12.*Ответы.*3.*Репосты.*1"))
        await browser.shot(page, f"threads-posts-{width}-{theme}")
        # Набранный ключ переживает обновление раздела.
        await panel.get_by_text("Сменить ключ").click()
        await key.fill("fixture-draft")
        await panel.get_by_text("Подробнее", exact=True).click()
        await expect(panel.get_by_role("button", name="Проверить сервер")).to_be_visible()
        await expect(panel).to_contain_text("Инструментов")
        async with page.expect_response(re.compile("api/hub/status")):
            await browser.window(page, "office").get_by_role("button", name="Обновить раздел", exact=True).click()
        await expect(key).to_have_value("fixture-draft")
        assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth")
        await panel.get_by_role("button", name="Закрыть карточку").click()
        await expect(screen.locator("[data-key='threads']")).to_contain_text("@demo_owner")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("dark", [True, False])
@pytest.mark.parametrize("width", [375, 1280])
async def test_instagram_card_sends_the_form_and_forgets_the_cookies(served, chromium, width, dark):
    page, errors, screen, panel = await open_page(chromium, served, width, dark=dark)
    theme = "dark" if dark else "light"
    sent = []

    async def login(route):
        sent.append(route.request.post_data_json)
        await route.fulfill(json={"state": "connected", "linked": True, "hint": ""})

    try:
        await page.route("**/api/connectors/instagram/login", login)
        row = screen.locator("[data-key='instagram']")
        await expect(row).to_contain_text("Нужен вход")
        await row.locator(".cn-open").click()
        await expect(panel.get_by_role("button", name="Подключить", exact=True)).to_be_visible()
        assert await panel.locator(".primary:visible").count() == 1
        assert not await panel.get_by_role("button", name="Отключить", exact=True).count()
        await browser.shot(page, f"instagram-{width}-{theme}")
        cookies = panel.get_by_label("Cookies Instagram")
        assert await cookies.get_attribute("type") == "password"
        await cookies.fill("fixture")
        await panel.get_by_role("button", name="Подключить", exact=True).click()
        await expect(panel.get_by_text("Подключён", exact=True).first).to_be_visible()
        assert sent == [{"cookies": "fixture"}]
        await expect(cookies).to_be_hidden()
        await expect(panel.get_by_role("button", name="Отключить", exact=True)).to_be_visible()
        assert not await cookies.input_value() and not await panel.locator(".primary:visible").count()
        await browser.shot(page, f"instagram-on-{width}-{theme}")
        await expect(row).to_contain_text("Подключён")
        assert not errors
    finally:
        await page.context.close()


async def test_broken_server_of_an_account_is_seen_on_its_row(served, chromium):
    broken = [{"id": "own", "title": "Личные", "connectors": [
        server("vera/threads", "Threads", "down", None, error="нет ответа (timeout)")]}]
    page, errors, screen, panel = await open_page(
        chromium, served, 1280, **{r"/api/hub/status$": {"total": 1, "ok": 0, "down": 1, "categories": broken}})
    try:
        row = screen.locator("[data-key='threads']")
        await expect(row).to_contain_text("Не отвечает")
        await row.locator(".cn-open").click()
        await expect(panel.locator(".cn-status:visible")).to_have_text("Не отвечает")
        await expect(panel.get_by_text("Сервер для агентов: нет ответа (timeout)")).to_be_visible()
        await expect(panel.get_by_role("button", name="Проверить сервер")).to_be_visible()
        assert not errors
    finally:
        await page.context.close()


async def test_login_of_a_server_stands_on_the_row_of_its_service(served, chromium):
    waiting = [{"id": "own", "title": "Личные", "connectors": [
        server("vera/cloudflare", "Cloudflare", "no_secret", None, login=True, row_id=7, error="нужно войти заново")]}]
    admin = {**ADMIN, "upstreams": [{**ADMIN["upstreams"][0], "id": 7, "project": "vera", "slug": "cloudflare",
                                     "title": "Cloudflare", "state": "no_secret", "login": True, "auth_kind": "oauth"}]}
    page, errors, screen, panel = await open_page(chromium, served, 1280, **{
        r"/api/hub/status$": {"total": 1, "ok": 0, "down": 0, "categories": waiting}, r"/api/vera/hub/admin$": admin})
    try:
        row = screen.locator("[data-key='sites']")
        await expect(row).to_contain_text("Нужен вход")
        await expect(row.get_by_role("button", name=re.compile("^Войти"))).to_be_visible()
        assert not await screen.locator("[data-key='vera/cloudflare']").count()
        await row.locator(".cn-open").click()
        await expect(panel.get_by_role("button", name="Войти через браузер")).to_be_visible()
        assert not errors
    finally:
        await page.context.close()


async def test_search_finds_a_server(served, chromium):
    page, errors, screen, _ = await open_page(chromium, served, 1280)
    try:
        rows = screen.locator(".cn-tools .cn-row")
        await expect(rows).to_have_count(6)
        await screen.get_by_role("searchbox", name="Поиск серверов").fill("git")
        await expect(rows).to_have_count(1)
        await screen.get_by_role("searchbox", name="Поиск серверов").fill("нет такого")
        await expect(screen.get_by_text("Совпадений нет.")).to_be_visible()
        assert not errors
    finally:
        await page.context.close()
