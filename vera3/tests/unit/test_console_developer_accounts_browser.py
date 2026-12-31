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
        stage = graph.locator(".ag-directory-results")
        sections = stage.locator(".ag-account[data-family]")
        await expect(sections).to_have_count(6)
        assert await sections.evaluate_all("nodes=>nodes.map(n=>n.dataset.family)") == [
            "OpenAI", "OpenAI", "Claude", "Другие", "Другие", "Другие"]
        account = sections.first
        await expect(account.locator(".ag-found")).to_have_count(2)
        await expect(account).to_contain_text(email)
        await expect(account).to_contain_text("В работе · 1")
        await expect(stage).not_to_contain_text("undefined")
        await expect(account.locator('.ag-found[aria-label="Аналитика"]')).to_contain_text("Сверка карточек Офиса")
        await expect(account.locator('.ag-found[aria-label="Интерфейс"]')).not_to_contain_text("Сверка карточек Офиса")
        await expect(account.locator("progress")).to_have_count(2)
        assert await account.locator("progress").last.evaluate("p=>p.value") == 69
        assert "private-key" not in await graph.inner_html()
        assert "token other-data" not in await graph.inner_html()
        for width in (1280, 375):
            await page.set_viewport_size({"width": width, "height": 820})
            if width == 375:
                await graph.locator(".am-return").click()
            await expect(account).to_be_visible()
            assert await graph.evaluate("""el=>[el,...el.querySelectorAll('.ag-account,.am-panel,.ag-directory-results')].every(
                node=>node.scrollWidth<=node.clientWidth+1)""")
            await browser.shot(page, f"developer-groups-{width}")
            await account.locator('.ag-found[aria-label="Аналитика"]').click()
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
async def test_seven_separate_developers_fit_in_directory(served, chromium):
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
        cards = graph.locator(".ag-account[data-family]")
        await expect(cards).to_have_count(7)
        rows = cards.locator(".ag-found[data-kind=actor]")
        await expect(rows).to_have_count(7)
        for name in names:
            await expect(graph.locator(".ag-directory-results").get_by_role("button", name=name, exact=True)).to_have_count(1)
        for width, height in ((1280, 800), (1920, 1050), (375, 820)):
            await page.set_viewport_size({"width": width, "height": height})
            await rows.last.scroll_into_view_if_needed()
            await expect(rows.last).to_be_in_viewport()
            assert await graph.locator(".ag-directory-results").evaluate("""el => {
              const boxes = [...el.querySelectorAll('.ag-account')].map(n => n.getBoundingClientRect());
              return el.scrollWidth <= el.clientWidth + 1 && boxes.every((box,i) =>
                !i || box.top >= boxes[i-1].bottom - 1);
            }""")
            await browser.shot(page, f"developer-directory-{width}")
        current = graph.locator('.ag-found[aria-label="Asus Office Status"]')
        await expect(current.locator(".ag-brief")).to_contain_text("Исправить остановку обхода")
        await current.click()
        await expect(current).to_have_attribute("aria-pressed", "true")
        await expect(graph.locator(".am-panel")).to_contain_text("Исправить остановку обхода")
        assert not errors
    finally:
        await page.context.close()
