"""Group confirmed developers by account without changing event addresses."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_dispatcher_passport_browser import BASE

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
async def test_developer_accounts(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    page.set_default_timeout(6000)

    def member(ref, name, model="GPT-5", machine="Acer"):
        task = {"room": "main", "task_id": "sample", "label": "Сверка карточек Офиса",
                "lease_until": "2026-12-20T03:30:00"} if ref == "a" else None
        return {"reference": ref, "label": name, "model": model, "alive": True, "presence": "working" if task else "free", "status": "ready", "current_task": task,
                "machine": machine, "runtime": "Windows", "stale": False, "cards_in_work": 0,
                "reported_at": "2026-12-20T03:18:15"}

    def group(provider, key, label, *sessions):
        return {"key": key, "label": label, "provider": provider, "sessions": sessions, "windows": [
            {"window": "5h", "percent_used": 12, "measured_at": "2026-12-20T03:18:15"},
            {"window": "week", "percent_used": 97, "measured_at": "2026-12-20T03:10:15"},
            {"window": "7d", "percent_used": 31, "measured_at": "2026-12-20T03:17:15Z"}]}

    email = "team@example.test"
    data = {"generated_at": "2026-12-20T03:20:00", "dispatcher": BASE, "counters": {"unassigned_cards": 0},
            "accounts": [
                group("anthropic", "private-key-1", email, member("c", "Проверка", "Claude Sonnet", "VPS")),
                group("openai", "private-key-2", email, member("a", "Аналитика"), member("z", "Интерфейс")),
                group("openai", "private-key-3", "work@example.test", member("b", "Бэкенд", machine="VPS")),
                group(None, None, email, member("1", "Сессия 1", ""), member("2", "Сессия 2", "")),
                group("unknown", None, "token other-data", member("3", "Сессия 3", "")),
            ]}
    people = [{"registration_reference": "a", "confirmed": True, "online": True, "state": "busy",
               "agent": "dot", "session": "Session_A", "tasks": [
                   {"room": "main", "task_id": "sample", "title": "Проверить карточку проекта"}]}]
    try:
        await page.route("**/api/agents", lambda r: r.fulfill(json=data))
        await page.route("**/api/overview", lambda r: r.fulfill(json={
            "executors": people, "registrations": [], "flow": [], "sla_days": [], "generated_at": data["generated_at"]}))
        await page.reload()
        await page.evaluate("location.hash='agents-live'")
        graph = page.locator(".am-shell")
        await graph.locator('.am-node[aria-label="Разработка"]').click()
        stage = graph.locator(".am-stage")
        sections = stage.locator(".am-cluster[data-family]")
        await expect(sections).to_have_count(6)
        assert await sections.evaluate_all("nodes=>nodes.map(n=>n.dataset.family)") == [
            "OpenAI", "OpenAI", "Claude", "Другие", "Другие", "Другие"]
        account = sections.first
        await expect(account.locator(".am-node")).to_have_count(2)
        await expect(account).to_contain_text(email)
        await expect(account).to_contain_text("В работе · 1")
        await expect(stage).not_to_contain_text("undefined")
        await expect(account.locator('.am-node[aria-label="Аналитика"]')).to_contain_text("Сверка карточек Офиса")
        await expect(account.locator('.am-node[aria-label="Интерфейс"]')).not_to_contain_text("Сверка карточек Офиса")
        await expect(account.locator("progress")).to_have_count(2)
        assert await account.locator("progress").last.evaluate("p=>p.value") == 69
        assert "private-key" not in await graph.inner_html()
        assert "token other-data" not in await graph.inner_html()
        for width in (1280, 375):
            await page.set_viewport_size({"width": width, "height": 820})
            if width == 375:
                await graph.get_by_label("Участник карты").select_option(label="Разработка")
            await expect(account).to_be_visible()
            assert await graph.evaluate("""el=>[el,...el.querySelectorAll('.am-cluster,.am-panel,.am-scroll')].every(
                node=>node.scrollWidth<=node.clientWidth+1)""")
            await browser.shot(page, f"developer-groups-{width}")
            await account.locator('.am-node[aria-label="Аналитика"]').click()
            panel = graph.locator(".am-panel")
            await expect(panel.locator(".ag-window:visible")).to_have_count(2)
            await expect(panel.get_by_role("button", name="Сверка карточек Офиса", exact=True)).to_be_visible()
            await expect(panel.locator(".ag-session:visible")).to_contain_text("Проверить карточку проекта")
            await expect(panel.locator(".ag-session:visible")).to_contain_text(email)
            await browser.shot(page, f"developer-profile-{width}")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_seven_separate_developers_fit_on_map(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    page.set_default_timeout(6000)
    names = ["Asus astra", "Asus Office Intake QA", "Asus Office Status", "Сессия 1",
             "Сессия 2", "Проверка интерфейса", "Поддержка"]
    accounts = [{"key": None, "provider": None, "label": None, "windows": [], "sessions": [{
        "reference": f"member-{i}", "label": name, "model": "GPT-6", "machine": "Asus",
        "alive": True, "presence": "working" if i == 2 else "free", "status": "ready", "stale": False,
        "cards_in_work": int(i == 2),
        "current_task": {"room": "main", "task_id": "sample", "label": "Исправить остановку обхода",
                         "lease_until": "2026-12-20T03:30:00"} if i == 2 else None,
        "runtime": "Windows", "reported_at": "2026-12-20T03:18:15"}]} for i, name in enumerate(names)]
    try:
        await page.route("**/api/agents", lambda r: r.fulfill(json={
            "generated_at": "2026-12-20T03:20:00", "dispatcher": BASE, "accounts": accounts,
            "counters": {"unassigned_cards": 0}}))
        await page.route("**/api/overview", lambda r: r.fulfill(json={
            "executors": [], "registrations": [], "flow": [], "sla_days": [],
            "generated_at": "2026-12-20T03:20:00"}))
        await page.reload()
        await page.evaluate("location.hash='agents-live'")
        graph = page.locator(".am-shell")
        await graph.locator('.am-node[aria-label="Разработка"]').click()
        cards = graph.locator(".am-cluster[data-family]")
        await expect(cards).to_have_count(7)
        await browser.shot(page, "compact-map")
        assert await graph.locator(".am-scroll").evaluate("""el=>{
          const cards=[...el.querySelectorAll('.am-cluster[data-family]')];
          return el.scrollHeight<=el.clientHeight+1 && el.scrollWidth<=el.clientWidth+1 &&
            new Set(cards.map(c=>c.offsetLeft)).size>=2;
        }""")
        await page.set_viewport_size({"width": 1920, "height": 1050})
        await graph.evaluate("el=>el.style.gridTemplateColumns='940px minmax(0,1fr)'")
        await expect(cards.first).to_be_visible()
        assert await cards.evaluate_all("els=>new Set(els.map(el=>el.getBoundingClientRect().left)).size>=3")
        await browser.shot(page, "compact-map-wide")
        await graph.evaluate("el=>el.style.removeProperty('grid-template-columns')")
        await page.set_viewport_size({"width": 1280, "height": 800})
        await cards.nth(2).locator(".am-node").click()
        await expect(cards.nth(2).locator(".am-node")).to_have_attribute("aria-pressed", "true")
        assert not errors
    finally:
        await page.context.close()
