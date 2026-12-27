"""Owner monitoring, isolated hourly data and sparse model history."""
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio


def _sample(period):
    calls = [28, 35, 46, 68, 93, 117, 77, 55, 31, 44, 64, 88, 89, 56, 31, 45, 55, 64, 71, 111, 130, 109, 70, 0]
    failures = [0, 1, 0, 2, 3, 1, 2, 0, 0, 2, 1, 0, 1, 3, 2, 1, 1, 0, 0, 1, 3, 1, 0, 0]
    hourly = period == "24h"
    start = datetime(2026, 12, 1, tzinfo=UTC)
    points = [{"ts": (start + timedelta(hours=i if hourly else i * 24)).isoformat(),
               "requests": n, "errors": failures[i]} for i, n in enumerate(calls)]
    series = {"names": ["Atlas", "Orion"], "series": [[int(n*.6) for n in calls], [int(n*.4) for n in calls]]}
    def breakdown(names):
        remaining = list(calls)
        rows = []
        for i, name in enumerate(names):
            chunks = [int(n * ((j + i) % 5) / 12) for j, n in enumerate(remaining)] if i else []
            if i == len(names) - 1:
                chunks = remaining
            elif not i:
                chunks = [max(f, n // 3) for n, f in zip(calls, failures, strict=True)]
            remaining = [n - c for n, c in zip(remaining, chunks, strict=True)]
            rows.append({"name": name, "calls": chunks, "errors": failures if not i else [0] * len(calls)})
        return rows

    return {"bucket": "hour" if hourly else "day", "period": period, "series": points,
            "attempts": {"calls": 1628, "err_n": 44, "spend": 12.52, "success": 97.3, "avg_lat": 364,
                         "p95_ms": 780, "cache_read": 42500, "tin": 125000, "tout": 12580, "cache_hit": 34},
            "previous_attempts": {"calls": 1268, "spend": 13.80}, "end": "2026-12-02T00:00:00Z",
            "activity": {"chains": breakdown(["chat-smart", "chat-fast", "agent.office.pm", "agent.office.qa"]),
                         "models": breakdown(["Atlas", "Orion", "Lumen", "Polaris", "Nova"])},
            "models": {"calls": series, "spend": {"names": [], "series": []}},
            "projects": [{"name": "Пример", "calls": 825, "spend": 7.5}],
            "providers": [{"provider": "Atlas", "alive": 3, "total": 4, "cooling": 1, "dead": 0,
                           "disabled": 0, "calls_1h": 170, "errs_1h": 2}],
            "queue": {"by_status": {"running": 5, "pending": 7, "done": 518, "error": 3}, "failed_24h": 2}}


@pytest.mark.parametrize("width", [320, 375, 768, 1280])
async def test_overview_monitoring(served, chromium, width, monkeypatch):
    monkeypatch.setitem(shared.WIDTHS, 320, 700)
    page, errors = await shared.open_console(chromium, served, width, "#usage")

    async def observe(route):
        period = parse_qs(urlsplit(route.request.url).query)["period"][0]
        await route.fulfill(json={} if period == "30d" else _sample(period))

    try:
        await page.route("**/studio/broker/overview?*", observe)
        await page.reload()
        monitor = shared.window(page, "broker").locator(".bm")
        await monitor.locator(".bm-traffic").wait_for()
        assert await monitor.locator(".bm-card").count() == 2
        assert await monitor.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
        assert await monitor.locator(".bm-card").first.evaluate(
            "el=>getComputedStyle(el).borderTopWidth === '0px'")
        await shared.shot(page, f"broker-overview-{width}")
        theme = page.get_by_role("button", name="Тёмная тема")
        await theme.click()
        await shared.shot(page, f"broker-overview-light-{width}")
        await theme.click()
        rate = monitor.get_by_role("slider", name="Доля ошибок")
        chain = monitor.get_by_role("slider", name="Умный чат · chat-smart")
        main = monitor.get_by_role("slider", name="Запросы и ошибки")
        assert await main.locator("rect[rx]").count() > 0
        await monitor.locator(".bm-activity").scroll_into_view_if_needed()
        await shared.shot(page, f"activity-{width}")
        await monitor.get_by_text("Показать все · 5").click()
        await monitor.get_by_role("slider", name="Nova").wait_for()
        await chain.press("End")
        assert "ошибок 0" in await main.get_attribute("aria-valuetext")
        assert await monitor.locator(".bm-activity .bm-readout b").all_text_contents() == ["0"] * 18
        assert await chain.locator("rect[rx]").count() > 0
        await rate.press("End")
        assert await rate.get_attribute("aria-valuetext") == "01.12 23:00 UTC · —"
        assert await monitor.locator(".bm-model .bm-legend b").all_text_contents() == ["0", "0"]
        assert await monitor.locator(".bm-model .bm-mini").count() == 2
        assert await monitor.locator(".bm-card").first.locator(".bm-x small").count() == 5
        await rate.press("Home")
        assert await rate.get_attribute("aria-valuetext") == "01.12 00:00 UTC · 0 %"
        await monitor.get_by_role("button", name="Расходы", exact=True).click()
        await monitor.get_by_text("Нет списаний за период").wait_for()
        await monitor.get_by_role("button", name="7 суток").click()
        await monitor.locator(".bm-card").first.get_by_text("01.12", exact=True).wait_for()
        await monitor.get_by_role("button", name="30 суток").click()
        await monitor.get_by_text("Мониторинг Брокера временно недоступен.").wait_for()
        assert not await monitor.locator(".bm-card").count()
        await monitor.get_by_role("button", name="24 часа").click()
        await monitor.locator(".bm-traffic").wait_for()
        async with page.expect_request(lambda req: "broker/requests?" in req.url and "status=failed" in req.url):
            await monitor.get_by_role("button", name="Журнал ошибок").click()
        if width == 1280:
            await shared.go(page, "broker", "usage")
            await monitor.locator(".bm-queue").wait_for()
            async with page.expect_request(lambda req: "broker/requests?" in req.url and
                                           "status=pending" in req.url and "type=job" in req.url):
                await monitor.locator(".bm-queue").get_by_role("button", name="7 Ожидают").click()
        assert not errors
    finally:
        await page.context.close()
