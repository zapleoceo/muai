"""K4 в браузере: лента внутри стойки входящих — шаги меняются на месте, новая строка ≤2 с, пустая лента честная."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from test_console_live_store_browser import new_page

expect = browser.playwright.expect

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
            "outcome": {"label": "Ждёт разбора", "reason": None, "actor": None, "at": None},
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
    await page.locator(".vo-scene [data-vo-station=in]").click()
    feed = page.locator(".vo-arrivals")
    await feed.locator(".feed-row").nth(1).wait_for()
    first = feed.locator(".feed-row[data-key='2']")
    await expect(first.locator(".feed-steps")).to_be_hidden()
    await first.locator("summary").click()
    await expect(first.locator(".feed-steps")).to_be_visible()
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
    await expect(first.locator(".feed-steps")).to_be_visible()
    assert await feed.locator(".feed-row").count() == 3
    await page.evaluate("emit('change', {topic: 'tasks', cursor: '2'}, 2)")
    await page.wait_for_load_state("networkidle")
    assert await page.locator(".vo-arrivals").count() == 1
    assert not problems
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_feed_summary_shows_real_outcomes_in_action_order(served, chromium, width):
    context, page, problems = await new_page(chromium, served, width)
    created, dismissed, waiting = row(1, decided="done"), row(2, decided="done"), row(3)
    created.update(title="Ошибка при импорте", outcome={"label": "Создана задача №123", "reason": None,
                   "actor": "dot", "at": "2026-12-19T08:06:00Z"},
                   task={"id": "vera-inbox-123", "room": "main", "state": "Ещё не взяли", "holder": None})
    created["steps"][-1]["ms"] = 2400
    dismissed["outcome"] = {"label": "Действий не требуется", "reason": "Служебное уведомление",
                            "actor": "Правило Офиса", "at": "2026-12-19T08:07:00Z"}
    waiting["title"] = "Содержание недоступно"
    await serve_feed(context, [{"items": [created, dismissed, waiting], "etag": "ok"}])
    await page.goto(f"{served}/console/")
    await page.locator(".vo-scene [data-vo-station=in]").click()
    feed = page.locator(".vo-arrivals")
    first = feed.locator(".feed-row[data-key='1']")
    summary = first.locator("summary")
    moment = await page.evaluate("""() => new Date('2026-12-19T08:06:00Z').toLocaleTimeString(
        'ru-RU', { hour: '2-digit', minute: '2-digit' })""")
    await expect(summary.locator(".feed-summary")).to_have_text("Ошибка при импортеСоздана задача №123Дот" + moment)
    await expect(summary.locator("time")).to_have_attribute("datetime", "2026-12-19T08:06:00Z")
    await expect(summary).to_have_css("padding-left", "10px")
    await expect(first.get_by_text("2,4 с", exact=True)).to_be_hidden()
    await expect(feed.locator(".feed-row[data-key='2'] summary")).to_contain_text("Служебное уведомление")
    pending = feed.locator(".feed-row[data-key='3'] summary")
    await expect(pending).to_contain_text("Содержание недоступно")
    assert await pending.locator("time, .feed-author").count() == 0
    await feed.get_by_role("searchbox").fill("импорт")
    await expect(feed.locator(".feed-row")).to_have_count(1)
    await feed.get_by_role("searchbox").clear()
    await summary.click()
    await browser.shot(page, f"{width}-inbox-outcomes")
    await expect(first.get_by_text("2,4 с", exact=True)).to_be_visible()
    await expect(first.get_by_role("link", name="Открыть карточку")).to_have_attribute("href", "#task:main:vera-inbox-123")
    await expect(first.get_by_text("Ещё не взяли")).to_be_visible()
    assert await feed.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not problems
    await context.close()


async def test_empty_feed_shows_honest_empty_state(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    await serve_feed(context, [{"items": [], "etag": "e"}])
    await page.goto(f"{served}/console/")
    await page.locator(".vo-scene [data-vo-station=in]").click()
    await page.locator(".vo-arrivals .feed-empty", has_text="Входящих пока нет").wait_for()
    assert await page.locator(".vo-arrivals .feed-row").count() == 0
    assert not problems
    await context.close()


async def test_new_rows_wait_under_counter_while_scrolled(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    old = [row(i, triage="done", decided="done") for i in range(30, 0, -1)]
    pages = [{"items": old, "etag": "a"}]
    await serve_feed(context, pages)
    await page.goto(f"{served}/console/")
    await page.locator(".vo-scene [data-vo-station=in]").click()
    await page.locator(".feed-row[data-key='1']").wait_for()
    await page.evaluate("document.querySelector('.feed-list').scrollTop = 300")
    await page.evaluate("emit('hello', {cursor: 1, topics: {tasks: '1', inbox_feed: 'a'}}, 1)")
    pages[0] = {"items": [row(31), *old], "etag": "b"}
    await page.evaluate("emit('change', {topic: 'inbox_feed', cursor: 'b'}, 1)")
    await page.locator(".feed-newer", has_text="Новых: 1").wait_for()
    assert await page.locator(".feed-row[data-key='31']").count() == 0
    changed = [row(31), row(30, triage="active"), *old[1:]]
    pages[0] = {"items": changed, "etag": "c"}
    await page.evaluate("emit('change', {topic: 'inbox_feed', cursor: 'c'}, 1)")
    await page.locator(".feed-row[data-key='30'] [data-state=active]").wait_for(state="attached")
    assert await page.locator(".feed-newer", has_text="Новых: 1").is_visible()
    assert await page.locator(".feed-row[data-key='31']").count() == 0
    await page.locator(".feed-newer").click()
    await page.locator(".feed-row[data-key='31']").wait_for()
    assert not problems
    await context.close()
