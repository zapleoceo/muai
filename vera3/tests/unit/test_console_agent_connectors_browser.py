"""Exercise the agent permission UI with local, synthetic connector metadata only."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def test_agent_connector_permissions(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    role, tool = "role:vera:secretary", "tool:vera:dispatcher"
    sniffer, studio = "tool:sniffer:sniffer", "persona:report"
    subjects = {key: {"id": key, "rev": 1, "allow": []} for key in (role, tool, sniffer, studio)}
    states = [("Календарь", "ok"), ("Документы", "down"), ("Чат", "pending"),
              ("Почта", "off"), ("Диски", "no_secret"), ("События", "needs_setup")]
    catalog = [{"title": title, "id": "vera/" + state, "state": state,
                "enabled": state not in {"off", "needs_setup"}, "token": "hidden-test-value"}
               for title, state in states]
    posts = []
    catalog[-1].update(enabled=True, reason="Подключите адаптер для чтения")
    for slug in ("catalog", "personal", "owner"):
        catalog.append({"id": "sniffer/" + slug, "title": "SnifferBot", "enabled": True,
                        "state": "down" if slug == "owner" else "ok"})
    subjects[role]["allow"] = [c["id"] for c in catalog[-3:]]

    async def rights(route):
        if route.request.method == "GET":
            await route.fulfill(json={"subjects": list(subjects.values()), "connectors": catalog})
            return
        payload = route.request.post_data_json
        posts.append(payload)
        key = payload["subject_id"]
        if key == studio:
            await route.fulfill(status=409, json={"detail": "hidden-test-value"})
            return
        subject = subjects[key]
        subject.update(rev=subject["rev"] + 1, allow=[payload["connector_id"]] if payload["grant"] else [])
        if key == role:
            subjects[tool].update(rev=2, inherited=subject["allow"], allow=subject["allow"])
        await route.fulfill(json={"subject": subject})

    async def team(route):
        agent = {"agent_def_id": "report", "name": "Автор отчётов", "active": True, "version": 1}
        await route.fulfill(json={"agents": [agent], "plans": [], "runs": [], "scheduler_enabled": False})

    try:
        await page.route("**/agents/connectors", rights)
        await page.route("**/studio/team", team)
        await page.route("**/sniffer/session", lambda route: route.fulfill(json={"sessions": []}))
        await page.route("**/sniffer/agent-settings", lambda route: route.fulfill(json={"version": 1, "prompt": ""}))
        await page.evaluate("location.hash='agents-live'")
        graph = page.locator(".am-shell")
        panel = graph.locator(".am-panel")
        await graph.get_by_role("button", name="Диспетчер", exact=True).click()
        field = panel.get_by_label("Промпт агента")
        await field.fill("Черновик инструкции")
        sections = panel.locator(".ag-access")
        await expect(sections).to_have_count(2)
        grant = "Разрешить · Календарь"
        revoke = "Отозвать · Календарь"
        await sections.first.locator(":scope > summary").click()
        group = sections.first.locator(".ag-sniffer")
        await expect(group).to_have_count(1)
        await expect(sections.first.locator(":scope > summary b")).to_have_text("1")
        await expect(group.locator("summary")).to_contain_text("Проверить подключения (1)")
        await sections.first.get_by_role("searchbox").fill("рассылки")
        await group.locator("summary").click()
        await expect(group.get_by_role("button", name="Отозвать · Личные рассылки")).to_be_visible()
        assert not posts
        await sections.first.get_by_role("searchbox").fill("")
        await sections.first.get_by_role("button", name=grant).click()
        await expect(sections.first.get_by_role("button", name=revoke)).to_be_visible()
        await sections.first.locator(":scope > summary").click()
        await sections.last.locator(":scope > summary").click()
        await expect(sections.last).to_contain_text("По должности · На связи")
        await expect(sections.last).to_contain_text("Нужна настройка")
        await expect(sections.last).to_contain_text("Подключите адаптер для чтения")
        await expect(sections.last.get_by_role("button")).to_have_count(3)
        await sections.last.get_by_role("searchbox").fill("кален")
        await expect(sections.last.locator(".ag-permission")).to_have_count(1)
        await sections.last.get_by_role("searchbox").fill("")
        for width in (1280, 375):
            await page.set_viewport_size({"width": width, "height": 820})
            await sections.last.evaluate("el=>el.scrollIntoView({block:'center'})")
            assert await panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
            await browser.shot(page, f"agent-connectors-{width}")
        await sections.last.get_by_role("button", name=revoke).click()
        await expect(sections.last.get_by_role("button", name=grant)).to_be_visible()
        await expect(field).to_have_value("Черновик инструкции")
        if await panel.locator(".am-return").is_visible():
            await panel.locator(".am-return").click()
        await graph.locator(".ag-directory").get_by_role("button", name="Секретарь", exact=True).click()
        await expect(field).to_have_value("Черновик инструкции")
        await panel.get_by_label("Инструмент", exact=True).select_option("triage")
        await expect(sections.last).not_to_have_attribute("open", "")
        if await panel.locator(".am-return").is_visible():
            await panel.locator(".am-return").click()
        await graph.locator(".ag-directory").get_by_role("button", name="SnifferBot", exact=True).click()
        await sections.locator(":scope > summary").click()
        await sections.get_by_role("button", name=grant).click()
        await expect(sections.get_by_role("button", name=revoke)).to_be_visible()
        if await panel.locator(".am-return").is_visible():
            await panel.locator(".am-return").click()
        await graph.locator(".ag-directory").get_by_role("button", name="Автор отчётов", exact=True).click()
        await sections.locator(":scope > summary").click()
        await sections.get_by_role("button", name=grant).click()
        await expect(sections.get_by_role("alert")).to_contain_text("Права уже изменились")
        await expect(sections.get_by_role("button", name=grant)).to_be_enabled()
        assert "hidden-test-value" not in await graph.inner_html()
        assert posts == [{"subject_id": key, "connector_id": "vera/ok", "expected_rev": rev, "grant": add}
                         for key, rev, add in [(role, 1, True), (tool, 2, False), (sniffer, 1, True), (studio, 1, True)]]
        assert all("409 (Conflict)" in error for error in errors)
    finally:
        await page.context.close()
