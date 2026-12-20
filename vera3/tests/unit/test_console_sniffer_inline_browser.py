"""Встроенная сессия SnifferBot без переходов и живых обращений в Telegram."""
import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_sniffer_settings_inline(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 820})
    try:
        await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
        writes = []
        flow = "x" * 22

        async def session_api(route):
            req = route.request
            if req.method == "GET":
                records = [{"phone": "***123", "is_active": True}] if len(writes) == 3 else []
                await route.fulfill(json={"sessions": records, "can_reauth": True})
                return
            writes.append(req.post_data_json)
            status = ["code_required", "password_required", "saved"][len(writes) - 1]
            await route.fulfill(json={"status": status, "flow_id": flow})

        await context.route("**/api/sniffer/session**", session_api)
        page = await context.new_page()
        page.set_default_timeout(8000)
        await page.goto(f"{served}/console/static/js/views/sniffer.js")
        assert "function snifferSettings" in await page.content()
        await page.evaluate("""async () => {
            history.replaceState({}, "", "/console/#agents-live");
            const {snifferSettings} = await import("/console/static/js/views/sniffer.js");
            const panel = document.createElement("div");
            panel.className = "sniffer-inline";
            panel.style.width = "min(270px, 100%)";
            document.body.replaceChildren(panel);
            window.sn = snifferSettings(panel, {});
        }""")
        panel = page.locator(".sniffer-inline")
        await expect(panel.get_by_text("Нет подключённых сессий Telegram.")).to_be_visible()
        assert await panel.locator("a").count() == 0
        assert not writes
        await panel.get_by_role("button", name="Получить код").click()
        code = panel.get_by_label("Код из Telegram")
        await code.fill("03215")
        await page.evaluate("window.sn.refresh()")
        await expect(code).to_have_value("03215")
        await panel.get_by_role("button", name="Подтвердить").click()
        await panel.get_by_label("Пароль Telegram").fill("test-only")
        await panel.get_by_role("button", name="Подтвердить").click()
        await expect(panel.get_by_text("Сессия Telegram обновлена.")).to_be_visible()
        await expect(panel.get_by_text("***123")).to_be_visible()
        assert writes == [{"phone": ""}, {"flow_id": flow, "code": "03215"}, {"flow_id": flow, "password": "test-only"}]
        assert page.url == f"{served}/console/#agents-live"
        assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth")
        await page.evaluate("window.sn.destroy()")
        assert await panel.locator("*").count() == 0
    finally:
        await context.close()
