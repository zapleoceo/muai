"""«Офис → Коннекторы»: серверы хаба, источники и доступ агентов на одном экране. Данные синтетические."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


def fixtures():
    base = {"project": "vera", "transport": "http", "personal_hub": True, "auth_kind": "none", "login": False,
            "has_secret": False, "error": "", "timeout_s": 30, "max_concurrency": 4, "url": "https://mcp.example/mcp"}
    upstreams = [{**base, "id": 1, "slug": "calendar", "title": "Календарь", "enabled": True, "state": "ok",
                  "category_id": "office"},
                 {**base, "id": 2, "slug": "docs", "title": "Документы", "enabled": False, "state": "off",
                  "category_id": None}]
    agents = [{"id": 1, "name": "dot", "token_prefix": "vh_dot", "allow": ["vera/calendar"], "enabled": True},
              {"id": 2, "name": "duet", "token_prefix": "vh_duet", "allow": ["personal"], "enabled": False}]
    subject = {"id": "tool:vera:dispatcher", "label": "Диспетчер", "rev": 1, "allow": [], "direct": [],
               "inherited": []}
    catalog = [{"id": "vera/calendar", "title": "Календарь", "enabled": True, "state": "ok", "reason": None},
               {"id": "vera/docs", "title": "Документы", "enabled": False, "state": "off", "reason": None},
               {"id": "source:gmail", "title": "Gmail", "enabled": False, "state": "needs_setup", "reason": "x"}]
    return upstreams, agents, subject, catalog


@pytest.mark.parametrize("width", [375, 1280])
async def test_connectors_and_agent_access_on_one_screen(served, chromium, width):
    upstreams, agents, subject, catalog = fixtures()
    hub_posts, inner_posts = [], []

    async def hub_admin(route):
        await route.fulfill(json={"upstreams": upstreams, "agents": agents, "projects": [{"key": "vera", "title": "Vera"}],
                                  "categories": [{"id": "office", "title": "Офис"}]})

    async def hub_agent(route):
        body = route.request.post_data_json
        hub_posts.append(body)
        next(a for a in agents if a["id"] == body["id"]).update(allow=body["allow"], enabled=body["enabled"])
        await route.fulfill(json={"ok": True})

    async def rights(route):
        if route.request.method == "GET":
            await route.fulfill(json={"subjects": [subject], "connectors": catalog, "unavailable": []})
            return
        body = route.request.post_data_json
        inner_posts.append(body)
        allow = ["vera/calendar"] if body["grant"] else []
        subject.update(rev=subject["rev"] + 1, allow=allow, direct=allow)
        await route.fulfill(json={"subject": subject})

    page, errors = await browser.open_console(chromium, served, width)
    try:
        await page.route("**/api/vera/hub/admin", hub_admin)
        await page.route("**/api/vera/hub/agent", hub_agent)
        await page.route("**/agents/connectors", rights)
        office = browser.window(page, "office")

        # Старый адрес «Настройки хаба» открывает вкладку «Подключения»: серверы по категориям и источники.
        await page.evaluate("location.hash = 'vera-hub-edit'")
        hub = office.locator("[data-view='connectors'] [data-section='hub']")
        await hub.get_by_role("heading", name="Офис", exact=True).wait_for()
        await hub.get_by_role("heading", name="Без категории", exact=True).wait_for()
        await expect(hub.locator("li", has_text="Документы").get_by_role("button", name="Включить Документы")).to_be_visible()
        await office.locator("[data-view='connectors'] h1", has_text="Коннекторы").wait_for()
        await office.locator("[data-tab='connector-access']").click()
        await page.wait_for_url("**/#connector-access")

        view = office.locator("[data-view='connector-access']")
        picker = view.get_by_label("Агент", exact=True)
        await picker.select_option(label="dot")
        await view.get_by_role("button", name="Отозвать · Календарь").click()
        await view.get_by_role("button", name="Разрешить · Календарь").wait_for()
        assert hub_posts[-1] == {"id": 1, "enabled": True, "allow": []}
        assert not await view.get_by_role("button", name="Разрешить · Документы").count()  # выключен
        await view.get_by_role("button", name="Разрешить · Календарь").click()
        await view.get_by_role("button", name="Отозвать · Календарь").wait_for()
        assert hub_posts[-1] == {"id": 1, "enabled": True, "allow": ["vera/calendar"]}

        await picker.select_option(label="duet · выключен")
        await view.get_by_text("Права вне личного хаба: personal", exact=False).wait_for()

        await picker.select_option(label="Диспетчер")
        await view.get_by_role("button", name="Разрешить · Календарь").click()
        await view.get_by_role("button", name="Отозвать · Календарь").wait_for()
        assert inner_posts == [{"subject_id": "tool:vera:dispatcher", "connector_id": "vera/calendar",
                                "grant": True, "expected_rev": 1}]
        assert "Gmail" not in await view.inner_text()

        await view.get_by_role("button", name="По коннектору", exact=True).click()
        await view.get_by_label("Коннектор", exact=True).select_option(label="Календарь · На связи")
        await view.get_by_text("Доступ есть у 2: dot, Диспетчер", exact=True).wait_for()
        await view.get_by_role("button", name="Отозвать · Диспетчер").click()
        await view.get_by_text("Доступ есть у 1: dot", exact=True).wait_for()
        assert inner_posts[-1]["grant"] is False

        content = office.locator(".content")
        assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"connector-access-{width}")
        assert errors == []
    finally:
        await page.context.close()
