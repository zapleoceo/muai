"""K4 в браузере: лента входящих дашборда — шаги меняются на месте, новая строка ≤2 с, пустая лента честная."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from test_console_live_store_browser import new_page

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


def steps(**states: str) -> list[dict]:
    names = {"received": "Получено", "triage": "Разбор", "dispatch": "Диспетчер", "decided": "Решение"}
    return [{"step": k, "label": v, "state": states.get(k, "pending"), "at": None, "ms": None,
             "detail": None, "optional": k == "dispatch"} for k, v in names.items()]


def row(i: int, **states: str) -> dict:
    return {"id": i, "source": "telegram", "account": "tg", "kind": "message", "title": f"Входящее {i}",
            "status": "new", "decision": None, "reaction": None, "sla_state": None, "task_id": None,
            "received_at": "2026-12-19T10:00:00", "steps": steps(received="done", **states)}


async def serve_feed(context, pages: list[dict]) -> None:
    async def feed(route):
        page = pages[0]
        await route.fulfill(json=page)

    await context.route(re.compile(r"/console/api/inbox/feed"), feed)


@pytest.mark.parametrize("width", [375, 1280])
async def test_feed_steps_move_in_place_and_new_row_appears(served, chromium, width):
    context, page, problems = await new_page(chromium, served, width)
    pages = [{"items": [row(2, triage="active"), row(1, triage="done", dispatch="skipped", decided="done")],
              "etag": "a"}]
    await serve_feed(context, pages)
    await page.goto(f"{served}/console/")
    feed = page.locator(".inbox-feed")
    await feed.locator(".feed-row").nth(1).wait_for()
    first = feed.locator(".feed-row[data-key='2']")
    assert await first.locator(".feed-step").count() == 4
    assert await first.locator(".feed-step[data-state=active]").count() == 1
    assert await first.locator(".feed-step[data-optional]").count() == 1
    await page.evaluate("window.kept = document.querySelector('.feed-row[data-key=\"2\"]')")

    await page.evaluate("emit('hello', {cursor: 1, topics: {tasks: '1', inbox_feed: 'a'}}, 1)")
    pages[0] = {"items": [row(3), row(2, triage="done", dispatch="done", decided="done"),
                          row(1, triage="done", dispatch="skipped", decided="done")], "etag": "b"}
    elapsed = await page.evaluate("""() => timeUntil(
      () => emit('change', {topic: 'inbox_feed', cursor: 'b'}, 1),
      () => document.querySelector('.feed-row[data-key="3"]')
        && !document.querySelector('.feed-row[data-key="2"] [data-state=active]'))""")
    assert elapsed <= 2000, f"новое входящее видно через {elapsed} мс"
    assert await page.evaluate("kept === document.querySelector('.feed-row[data-key=\"2\"]')")
    assert await feed.locator(".feed-row").count() == 3
    await page.evaluate("emit('change', {topic: 'tasks', cursor: '2'}, 2)")
    await page.wait_for_load_state("networkidle")
    assert await page.locator(".inbox-feed").count() == 1
    assert not problems
    await context.close()


async def test_empty_feed_shows_honest_empty_state(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    await serve_feed(context, [{"items": [], "etag": "e"}])
    await page.goto(f"{served}/console/")
    await page.locator(".inbox-feed .feed-empty", has_text="Входящих пока нет").wait_for()
    assert await page.locator(".inbox-feed .feed-row").count() == 0
    assert not problems
    await context.close()
