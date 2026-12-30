"""The agents landing page keeps the real route, then editable permission matrices."""
import pytest
import test_console_agent_access_browser as access
import test_console_browser as browser
from playwright.async_api import expect

pytestmark = pytest.mark.asyncio
served = browser.served
chromium = browser.chromium


@pytest.mark.parametrize("width", [375, 1280])
async def test_matrix_is_on_the_agents_page_with_real_grants(served, chromium, sqlite_db, width):
    await access.seed(sqlite_db, ["aib/broker"])
    page, errors = await browser.open_console(chromium, served, width)
    await page.route("**/console/api/agents/connectors", access.Inner().answer)
    try:
        await page.evaluate("location.hash='access'")
        view = browser.window(page, "team").locator("[data-view=agents-live]")
        matrix = view.get_by_role("region", name="Доступы к коннекторам")
        await expect(matrix).to_be_visible()
        await expect(view.locator("vera-agent-orbit, .am-lines")).to_have_count(0)
        assert await view.locator(".ag-routes").evaluate(
            "node => Boolean(node.compareDocumentPosition(node.parentElement.querySelector('.ag-access-matrices')) & Node.DOCUMENT_POSITION_FOLLOWING)")
        for label in ("Внешние агенты", "Агенты Веры"):
            await expect(matrix.get_by_role("columnheader", name=label, exact=False)).to_be_visible()
        await expect(matrix.get_by_role("columnheader", name="probe", exact=True)).to_be_visible()
        await expect(matrix.get_by_role("rowheader", name="Память")).to_be_visible()
        memory = matrix.get_by_role("switch", name="Доступ · Память · probe", exact=True)
        await expect(memory).to_have_attribute("aria-checked", "false")
        await memory.click()
        await expect(memory).to_have_attribute("aria-checked", "true")
        assert await access.stored(sqlite_db) == ["aib/broker", "vera/memory"]
        studio = view.get_by_role("region", name="Источники профилей Studio")
        await expect(studio).to_be_visible()
        assert await studio.get_by_role("table").evaluate("""table => {
          const cell = table.tBodies[0].rows[0].cells[0];
          const style = getComputedStyle(cell);
          return style.fontSize === style.getPropertyValue('--fs-m').trim()
            && style.position === 'sticky' && cell.offsetHeight >= parseInt(style.getPropertyValue('--row'), 10);
        }""")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


async def test_studio_matrix_changes_only_one_source_with_revision(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    policy = {"rev": 7, "role": "Аналитик", "department": "Отдел", "lead": None, "sources": ["queue"],
              "peers": [], "limit": 9, "rules": "Не менять другие поля"}
    profile = {"agent_def_id": "fixture-report", "name": "Матрица Studio", "version": 1,
               "model": "fixture-model", "active": True, "policy": policy, "used": 0}
    posts = []

    async def team(route):
        await route.fulfill(json={"agents": [profile], "plans": [], "runs": [], "scheduler_enabled": False})

    async def save(route):
        data = route.request.post_data_json
        posts.append(data)
        profile["policy"] = {**data, "rev": data["rev"] + 1}
        await route.fulfill(json=profile["policy"])

    try:
        await page.route("**/console/api/studio/team", team)
        await page.route("**/console/api/studio/policy/fixture-report", save)
        await page.evaluate("location.hash='access'")
        view = browser.window(page, "team").locator("[data-view=agents-live]")
        matrix = view.get_by_role("region", name="Источники профилей Studio")
        await expect(matrix.get_by_role("switch", name="Источник · Очередь Офиса · Матрица Studio")).to_have_attribute(
            "aria-checked", "true")
        target = matrix.get_by_role("switch", name="Источник · Поток задач · Матрица Studio")
        await expect(target).to_have_attribute("aria-checked", "false")
        assert not posts
        await target.click()
        await expect(target).to_have_attribute("aria-checked", "true")
        sent = {key: value for key, value in policy.items() if key != "limit"}  # the daily limit is gone from the form
        assert posts == [{**sent, "sources": ["queue", "activity"]}]
        assert not errors
    finally:
        await page.context.close()


async def test_partial_grant_data_is_not_an_editable_denial(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    profile = {"agent_def_id": "partial", "name": "Неполный профиль", "version": 1,
               "active": True, "model": "fixture-model", "policy": {"rev": 7}}
    connector = {"id": "vera/memory", "title": "Память", "state": "down"}
    writes = []

    async def hub(route):
        if route.request.method != "GET":
            writes.append(route.request.post_data_json)
        await route.fulfill(json={"categories": [{"id": "vera", "title": "Вера", "connectors": [connector]}],
                                  "clients": [{"id": 12, "name": "Нет прав в ответе", "rev": 3, "enabled": True},
                                              {"id": 13, "name": "Есть право", "rev": 4, "enabled": True,
                                               "access": {"vera/memory": {"level": "read"}}}]})

    try:
        await page.route("**/console/api/vera/hub/access", hub)
        await page.route("**/console/api/agents/connectors", access.Inner().answer)
        await page.route("**/console/api/studio/team", lambda route: route.fulfill(json={
            "agents": [profile], "plans": [], "runs": [], "scheduler_enabled": False}))
        await page.evaluate("location.hash='access'")
        view = browser.window(page, "team").locator("[data-view=agents-live]")
        external = view.locator('td[data-key="client:12"]')
        await expect(external.get_by_text("Неизвестно").first).to_be_visible()
        await expect(external.get_by_role("switch")).to_have_count(0)
        status = view.get_by_role("rowheader", name="Память Не отвечает")
        await expect(status.get_by_text("Не отвечает", exact=True)).to_be_visible()
        granted = view.get_by_role("switch", name="Доступ · Память · Есть право", exact=True)
        await expect(granted).to_have_attribute("aria-checked", "true")
        await expect(granted).to_have_accessible_description("Не отвечает")
        assert await granted.text_content() == "Есть"
        studio = view.locator('td[data-key="partial"]')
        await expect(studio.get_by_text("Неизвестно")).to_have_count(7)
        await expect(studio.get_by_role("switch")).to_have_count(0)
        assert not writes and not errors
    finally:
        await page.context.close()
