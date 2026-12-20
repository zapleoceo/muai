"""Broker requests, details and operational pages in the owner window."""
from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio

ROW = {"ref": "job-4", "request_id": "job-4", "state": "ok", "project": "vera",
       "model": "test-model", "created_at": "2026-12-10T10:00:00", "cost_usd": 0}


@pytest.mark.parametrize("width", [375, 1280])
async def test_broker_observability_views(served, chromium, sqlite_db, width):
    page, errors = await shared.open_console(chromium, served, width, "#broker-requests")
    seen = []

    async def data(route):
        url = urlsplit(route.request.url)
        path = url.path.removeprefix("/console/api/studio/broker/")
        query = parse_qs(url.query)
        seen.append((path, query))
        if path == "requests":
            result = {"items": [ROW], "next_page": None if query.get("page") else 1}
        elif path == "requests/job-4":
            result = {"summary": ROW, "job": {"id": 4, "status": "done", "retry_count": 0},
                      "attempts": [{"model": "confirmed-model", "status": "ok"}]}
        elif path == "audit":
            result = {"items": [{"id": 2, "actor": "owner", "action": "queue.activate"}], "next_before": None}
        elif path == "holds":
            result = {"items": [{"ref": "hold-4", "amount": 0}], "next_page": None, "total_amount": 0}
        else:
            result = {"version": "broker-fixture", "usage_retention_days": 30}
        await route.fulfill(json=result)

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    page.set_default_timeout(8000)
    await page.get_by_role("heading", name="Запросы").wait_for()
    await page.get_by_label("ID запроса").fill("job-4")
    await page.get_by_role("button", name="Применить").click()
    await page.locator("a.bo-export[href*='q=job-4']").wait_for()
    await page.get_by_role("button", name="Следующая страница").click()
    await page.get_by_role("button", name="С начала").wait_for()
    assert any(path == "requests" and q.get("page") == ["1"] for path, q in seen)
    await page.get_by_role("button", name="job-4", exact=False).click()
    await page.get_by_text("confirmed-model").wait_for()
    await page.get_by_role("button", name="Закрыть карточку").click()
    for key, expected in (("broker-audit", "queue.activate"), ("broker-holds", "hold-4"),
                          ("broker-settings", "broker-fixture")):
        await page.evaluate("(section) => location.hash = section", key)
        await page.get_by_text(expected, exact=True).wait_for()
    assert not errors
    await page.context.close()
