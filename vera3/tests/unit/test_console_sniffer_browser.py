"""Desktop and mobile Sniffer owner journeys in Vera's actual console shell."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

ROW = {"request": {"id": 41, "user_id": 3, "status": "done", "raw_query": "Синий велосипед <img src=x>",
                  "result_count": 1, "stages": {"search_ms": 41}}, "tokens": 321, "cost_usd": "0.002"}
USER = {"id": 3, "tg_user_id": 4443, "username": "bike", "is_blocked": False, "lang": "ru"}
FLOW = "n" * 22


@pytest.mark.parametrize("width", [390, 1280])
async def test_sniffer_mobile_bookmarks_filter_retry_and_telegram(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 900}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    writes = []

    async def api(route):
        path = route.request.url.split("/api/sniffer/", 1)[1]
        if route.request.method == "POST":
            writes.append((path, route.request.post_data_json))
        responses = {
            "overview": {"stats": {"users": 1}, "requests": [ROW], "users": [USER], "session": {"is_active": True}},
            "chain": {"status": "configured", "name": "agent.sniffer", "active": True,
                      "jobs_24h": 4, "last_served_model": "confirmed-provider-model"},
            "requests/41": {"item": {"row": ROW, "user": USER, "calls": [], "dialog": []}},
            "users/3": {"item": {"user": USER, "dialog": []}},
            "inventory": {"temporary_rejects": [{"key": "bike_chat", "reason": "temporary"}],
                          "retry_offers": {"bike_chat": {"decision": {"code": "ok"}, "attempts_used": 0}}},
            "reject-retry": {"status": "created"},
            "session": {"sessions": [], "can_reauth": True, "ttl_s": 600},
            "session/start": {"status": "code_required", "flow_id": FLOW, "ttl_s": 600},
            "session/verify": {"status": "saved"},
        }
        await route.fulfill(json=responses[path])

    await context.route(re.compile("/console/api/sniffer/"), api)
    page = await context.new_page()
    page.set_default_timeout(10000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(f"{served}/console/#sniffer:request:41")
    panel = page.locator("[data-view=sniffer]")
    await panel.get_by_role("heading", name="Запрос №41").wait_for()
    await panel.get_by_text("Подтверждённая модель · confirmed-provider-model").wait_for()
    assert page.url.endswith("#sniffer:request:41")
    assert await panel.get_by_text("Синий велосипед <img src=x>").is_visible()
    assert await panel.locator("img[src=x]").count() == 0
    await panel.get_by_role("link", name="К обзору").click()
    search = panel.get_by_role("searchbox", name="Поиск · Запросы")
    await search.fill("синий")
    await panel.get_by_role("link", name="41").click()
    await panel.get_by_role("link", name="К обзору").click()
    await search.wait_for()
    assert await search.input_value() == "синий"
    await panel.get_by_role("link", name="База").click()
    await panel.get_by_role("button", name="Повторить", exact=True).click()
    await panel.get_by_text("Повтор поставлен в очередь.").wait_for()
    assert writes[0][0] == "reject-retry" and writes[0][1]["key"] == "bike_chat"
    assert re.fullmatch("[0-9a-f]{32}", writes[0][1]["request_id"])
    assert await browser.no_sideways_scroll(page)
    await panel.get_by_role("link", name="Сессия Telegram").click()
    await panel.get_by_role("button", name="Получить код").click()
    await panel.get_by_role("textbox", name="Код из Telegram").fill("01234")
    await panel.get_by_role("button", name="Подтвердить").click()
    await panel.get_by_text("Сессия Telegram обновлена.").wait_for()
    assert writes[1:] == [("session/start", {"phone": ""}), ("session/verify", {"flow_id": FLOW, "code": "01234"})]
    assert "01234" not in page.url and FLOW not in page.url
    assert errors == []
    await context.close()
