"""Owner console usage report on desktop and mobile. All receipts are synthetic."""

import os
import re
from pathlib import Path

import pytest
import test_console_browser as browser
from dashboard.console.agent_usage import _bucket
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width,height", [(375, 740), (390, 844), (1280, 800), (1440, 1000)])
async def test_agent_usage_filters_and_charts(served, chromium, width, height):
    context = await chromium.new_context(viewport={"width": width, "height": height})
    await context.add_cookies(
        [{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(), "url": served}]
    )
    days = [f"2026-12-{i}" for i in range(14, 21)]
    rows = []
    for i, n in enumerate([9, 16, 12, 23, 15, 30, 19]):
        for model, price in [("Basic", 0.01), ("Pro", 0.04)]:
            rows.append(
                {
                    **_bucket((days[i], "D1", "sample-12", "server-dispatcher", model)),
                    "billing": "paid",
                    "calls": n,
                    "measured": n,
                    "priced": n,
                    "timed": n,
                    "latency_ms": 420 * n,
                    "usd": price * n,
                    "input": n * 240,
                    "output": n * 30,
                    "cache": n * 80,
                    "cached": n,
                    "cache_hits": n,
                    "cache_input": n * 240,
                    "cache_matched": n * 80,
                    "repeats": 1,
                    "repeat_tokens": 270,
                }
            )
    rows.append({**_bucket((days[-1], "Review", "sample-15", "office-work", "")), "work_ms": 4500000, "held_ms": 9000000,
                 "unknown_ms": 600000})
    for billing, tokens, agent, op in [
        ("free", 216, "Сортировка", "triage"),
        ("subscription", 380, "Embedding", "embed"),
        ("unknown", 92, "Runner", "office-run"),
        ("paid", 67, "Runner", "office-run"),
    ]:
        rows.append({
            **_bucket((days[-1], agent, "sample-17", op, "Lite")),
            "calls": 1, "measured": 1, "billing": billing, "input": tokens, "short": int(billing == "subscription"),
            "priced": 0, "usd": 9876.54, "repeat_usd": 9876.54,
        })
    rows.append({**_bucket((days[-1], "Legacy", "sample-18", "office-run", "")),
                 "calls": 1, "priced": 1, "usd": 9876.54})
    requests = []

    async def handle(route):
        requests.append(route.request.method)
        await route.fulfill(json={"as_of": "2026-12-20T10:00:00Z", "days": days, "rows": rows})

    await context.route(re.compile(r"/console/api/agent-usage\?"), handle)
    page = await context.new_page()
    page.set_default_timeout(8000)
    try:
        await page.goto(served + "/console/#agent-usage")
        view = page.locator(".au-screen")
        await expect(view.locator(".au-bars button")).to_have_count(7)
        await expect(view.locator(".au-reviews")).to_contain_text("Pro")
        tiles = view.locator(".au-tiles")
        await expect(tiles.locator("button")).to_have_count(6)
        values = [v.replace("\u00a0", "") for v in await tiles.locator("strong").all_text_contents()]
        assert values == ["6,20 $*", "67027", "216", "≥ 380", "≥ 92", "253"]
        await expect(view.locator(".au-coverage")).to_contain_text("Платных запросов без суммы · 1")
        await expect(view.locator(".au-coverage")).to_contain_text("Неизвестно, чем были заняты карточки: исполнитель молчал · ")
        assert "876,54" not in await view.inner_text()
        assert await view.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        assert len(requests) == 1
        if path := os.getenv("AGENT_USAGE_SCREENSHOTS"):
            await page.screenshot(path=Path(path) / f"agents-{width}.png")
            await view.locator(".au-chart").scroll_into_view_if_needed()
            await page.screenshot(path=Path(path) / f"chart-{width}.png")
            await view.locator(".au-reviews").scroll_into_view_if_needed()
            await page.screenshot(path=Path(path) / f"reviews-{width}.png")
        await tiles.get_by_text("По подписке", exact=True).click()
        await expect(view.locator(".au-chart")).to_contain_text("380")
        await view.get_by_role("button", name="Операции", exact=True).click()
        await expect(view.locator(".au-ranks")).to_contain_text("Разбор событий Веры")
        await expect(view.locator(".au-ranks")).to_contain_text("Индексация для поиска по смыслу")
        await view.get_by_label("Карточки", exact=True).select_option("sample-17")
        await expect(tiles.locator("strong").first).to_have_text("—")
        assert "$" not in await view.inner_text()
        await expect(view).to_contain_text("Нет данных о чтении из кэша")
        await view.get_by_text("Сбросить", exact=True).click()
        await view.get_by_label("Карточки", exact=True).select_option("sample-12")
        await expect(tiles.locator("strong").first).to_have_text("6,20 $")
        await expect(view).to_contain_text("Кэш измерен для 248 из 248 запросов · с чтением 248")
        await expect(view).to_contain_text("33,3")
        await view.get_by_label("Показатель", exact=True).select_option("cache")
        await expect(view.locator(".au-chart")).to_contain_text(re.compile(r"3\s?040"))
        await view.get_by_text("Сбросить", exact=True).click()
        await view.get_by_label("Агенты", exact=True).select_option("Review")
        await view.get_by_label("Показатель", exact=True).select_option("work_ms")
        await expect(view.locator(".au-chart")).to_contain_text("1 ч 15 мин*")
        await view.get_by_label("Показатель", exact=True).select_option("held_ms")
        await expect(view.locator(".au-chart")).to_contain_text("2 ч 30 мин")
        await view.get_by_text("Сбросить", exact=True).click()
        await view.get_by_label("Карточки", exact=True).select_option("sample-12")
        await view.get_by_role("button", name="Операции", exact=True).click()
        await expect(view.locator(".au-ranks")).to_contain_text("Разбор D1")
        assert requests == ["GET"]
    finally:
        await context.close()
