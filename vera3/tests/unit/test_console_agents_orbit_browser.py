"""Адресная история, поиск и выбор сотрудника в общем каталоге Пульта."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_dispatcher_passport_browser import BASE, pick

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_agent_directory_live_events(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    page.set_default_timeout(8000)
    at = "2026-12-20T03:20:00"
    sessions = [{"reference": f"unit-{i}", "label": f"Агент {i}", "model": "GPT-6", "machine": "Acer",
                 "status": "ready", "alive": True, "presence": "working" if i == 0 else "free",
                 "cards_in_work": int(i == 0), "reported_at": at} for i in range(14)]
    people = [{"registration_reference": session["reference"], "confirmed": True, "online": True,
               "state": "busy" if not i else "online", "agent": "codex", "session": f"Unit{i}", "tasks": []}
              for i, session in enumerate(sessions)]
    agents = {"dispatcher": BASE, "generated_at": at, "counters": {"unassigned_cards": 0},
              "accounts": [{"label": "team@example.test", "provider": "openai", "windows": [], "sessions": sessions}]}
    overview = {"generated_at": at, "registrations": [], "executors": people, "flow": [], "sla_days": []}
    first = {"agent": "codex", "session": "Unit0", "reference": "unit-0"}
    second = {"agent": "codex", "session": "Unit1", "reference": "unit-1"}
    event = {"id": "event:1", "at": at, "kind": "handoff_offer", "source": {"agent": "dispatcher"},
             "target": first, "label": "Назначение", "title": "Проверка каталога"}
    items = [event, {**event, "id": "event:2", "label": "Без получателя", "target": None}]
    try:
        await page.route("**/api/agents", lambda route: route.fulfill(json=agents))
        await page.route("**/api/overview", lambda route: route.fulfill(json=overview))
        await page.route("**/api/agents/activity", lambda route: route.fulfill(json={"items": items, "broker": []}))
        await page.clock.install()
        await page.reload()
        await page.evaluate("location.hash='agents-live'")
        root = browser.window(page, "team").locator(".am-shell")
        directory = root.locator(".ag-directory")
        results = directory.locator(".ag-directory-results")
        members = results.locator(".ag-found[data-kind=actor]")
        panel = root.locator(".am-panel")
        history = panel.locator(".am-history li")
        await expect(members).to_have_count(14)
        await expect(members.locator(".portrait")).to_have_count(14)
        await expect(history).to_have_count(2)
        await expect(history.first.locator(".am-direction")).to_have_text("Диспетчер→Агент 0")
        await expect(history.last.locator(".am-direction")).to_have_text("Диспетчер")
        await expect(root.locator(".am-orbit, .am-lines, .am-node")).to_have_count(0)
        assert await results.evaluate("""el => {
            const rows = [...el.querySelectorAll('.ag-found')].map(n => n.getBoundingClientRect());
            return el.scrollWidth <= el.clientWidth + 1 && rows.every((r,i) => !i || rows[i-1].bottom <= r.top+1);
        }""")
        await browser.shot(page, f"agents-directory-{width}")
        scope = directory.get_by_label("Команда или отдел")
        status = directory.get_by_label("Статус участника")
        search = directory.get_by_label("Поиск агентов")
        await scope.select_option("staff")
        await status.select_option("busy")
        await expect(members).to_have_count(1)
        await expect(members.locator("strong")).to_have_text("Агент 0")
        await status.select_option("")
        await search.fill("агент 13")
        await expect(members).to_have_count(1)
        await expect(members.locator("strong")).to_have_text("Агент 13")
        await search.fill("несуществующий сотрудник")
        await expect(results).to_contain_text("Нет совпадений")
        await search.fill("Агент 0")
        await pick(root, label="Агент 0")
        await expect(panel.locator(".am-selection")).to_have_attribute("data-kind", "actor")
        await expect(history).to_have_count(1)
        await expect(history).to_contain_text("Проверка каталога")
        await expect(panel).not_to_contain_text("Без получателя")
        await expect(members).to_have_attribute("aria-pressed", "true")
        items.insert(0, {**event, "id": "event:3", "source": second, "title": "Повторная проверка",
                         "at": "2026-12-20T03:21:00"})
        await page.clock.fast_forward(16000)
        await expect(history).to_have_count(2)
        await expect(history.first.locator(".am-direction")).to_have_text("Агент 1→Агент 0")
        await expect(search).to_have_value("Агент 0")
        await expect(scope).to_have_value("staff")
        await page.clock.fast_forward(16000)
        await expect(history).to_have_count(2)
        await expect(members).to_have_attribute("aria-pressed", "true")
        if width == 1280:
            await page.set_viewport_size({"width": width, "height": 490})
            await results.scroll_into_view_if_needed()
            bounds = await root.evaluate("""el => {
                const a = el.querySelector('.ag-directory').getBoundingClientRect();
                const b = el.querySelector('.am-panel').getBoundingClientRect();
                const r = el.querySelector('.ag-directory-results').getBoundingClientRect();
                return [a.right, b.left, r.top, r.bottom, innerHeight];
            }""")
            right, left, top, bottom, viewport = bounds
            assert right <= left + 1 and 0 <= top < bottom <= viewport + 1, bounds
        await browser.shot(page, f"agents-passport-{width}")
        await panel.locator(".am-return").click()
        await expect(directory).to_be_visible()
        await search.fill("")
        await scope.select_option("")
        await expect(members).to_have_count(14)
        await pick(root, label="Агент 1")
        await expect(history).to_have_count(1)
        await expect(history).to_contain_text("Повторная проверка")
        await pick(root, kind="coordinator")
        await expect(panel.locator(".am-selection")).to_have_attribute("data-kind", "coordinator")
        await pick(root, label="ОТК")
        await expect(panel.locator(".am-selection")).to_contain_text("ОТК")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
