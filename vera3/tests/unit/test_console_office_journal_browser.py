"""Журнал работы Офиса в настоящем Chromium: таблица, подгрузка и поиск."""

# ruff: noqa: F811
import json
import re
from datetime import timedelta

import pytest
import test_console_browser as browser_support
from playwright.async_api import expect
from test_console_browser import (  # noqa: F401
    chromium,
    no_sideways_scroll,
    open_console,
    served,
    window,
)
from test_console_office_journal import NOW, seed_journal, seed_many
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

pytestmark = pytest.mark.asyncio
LONG = "ochen-dlinnyy-nomer-kartochki-" * 4 + "20261225"


def letters(word: str, n: int) -> str:
    """Разные имена без номеров: номер человеку не показывается, и строки слились бы в одну."""
    return f"{word}{chr(97 + n // 26)}{chr(97 + n % 26)}"


async def open_section(chromium, served, monkeypatch, section, width):
    monkeypatch.setitem(browser_support.WIDTHS, width, 800)
    page, problems = await open_console(chromium, served, width, f"#{section}")
    screen = window(page, "office").locator(f"[data-view='{section}'] .jr-page")
    await screen.locator(".jr-table").wait_for(state="attached")
    return page, screen, problems


async def reading(content, part: float) -> list:
    """Прокрутить список и запомнить строку на экране: её ключ и место."""
    return await content.evaluate("""(el, part) => {
      el.scrollTop = el.scrollHeight * part;
      const top = el.getBoundingClientRect().top;
      const row = [...el.querySelectorAll('.jr-row')].find(n => n.getBoundingClientRect().top >= top);
      return [row.dataset.key, row.getBoundingClientRect().top];
    }""", part)


async def stays(content, spot: list) -> None:
    key, before = spot
    now = await content.evaluate("""(el, key) => [...el.querySelectorAll('.jr-row')]
      .find(n => n.dataset.key === key)?.getBoundingClientRect().top""", key)
    assert now is not None and abs(now - before) <= 2, (now, before)


async def fits(page, screen) -> bool:
    return await no_sideways_scroll(page) and await screen.evaluate("el => el.scrollWidth <= el.clientWidth + 1")


@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
@pytest.mark.parametrize("width", [320, 375, 1280, 1440])
async def test_work_journal_rows_and_details(chromium, served, monkeypatch, width):
    await seed_journal(monkeypatch)
    async with get_session() as db:
        db.add(Task(room="main", task_id=LONG, created_by="dot"))
        db.add(Event(room="main", task_id=LONG, kind="created", agent="broker-claude", at=NOW - timedelta(hours=2)))
    page, screen, problems = await open_section(chromium, served, monkeypatch, "office-journal", width)
    rows = screen.locator(".jr-row")
    await screen.get_by_text("Это все записи за 60 дней.").wait_for()
    assert await rows.count() == 6
    claim = rows.filter(has_text="Задача принята")
    assert await claim.locator("a").get_attribute("href") == "#task:main:personal-card"
    # служебное видно только после нажатия
    assert not await screen.get_by_text("Точное время").count()
    await claim.locator(".jr-what").click()
    details = screen.locator(".jr-more")
    await details.get_by_text("В журнале есть подтверждённый захват задачи.").wait_for()
    assert "ОТК принял" in await details.inner_text()
    await claim.locator(".jr-open").press("Enter")
    await details.wait_for(state="detached")
    work = rows.filter(has_text="Рабочая задача")
    assert not await work.locator("a").count()
    assert "do-not-emit" not in await screen.inner_text() and "STEP-42" not in await screen.inner_text()
    assert await fits(page, screen)
    height = await claim.evaluate("el => el.getBoundingClientRect().height")
    assert height <= (62 if width < 640 else 46)
    await screen.get_by_label("Поиск по журналу работы").fill("отк принял")
    await screen.locator(".jr-row").nth(1).wait_for(state="detached")
    assert "ОТК принял" in await rows.inner_text()
    await screen.get_by_label("Поиск по журналу работы").fill("нет такого")
    await screen.get_by_text("Ничего не нашлось.").wait_for()
    assert problems == []
    await page.context.close()


@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
async def test_work_journal_displays_progress_review(chromium, served, monkeypatch):
    monkeypatch.setattr("dashboard.console.office_journal.utc_naive_now", lambda: NOW)
    async with get_session() as db:
        db.add(Task(room="main", task_id="personal-card", created_by="dot"))
        db.add(Event(room="main", task_id="personal-card", kind="progress", agent="dot",
                     text="failed: Проверены 12 экранов", at=NOW))
    page, screen, problems = await open_section(chromium, served, monkeypatch, "office-journal", 1280)
    row = screen.locator(".jr-row").filter(has_text="Отчёт о работе")
    await row.get_by_text("Есть отчёт").wait_for()
    await row.get_by_role("button", name="Отчёт о работе").click()
    details = screen.locator(".jr-more")
    await details.get_by_text("Что сделано", exact=True).wait_for()
    assert await details.get_by_text("failed: Проверены 12 экранов", exact=True).is_visible()
    assert problems == []
    await page.context.close()


@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
async def test_work_journal_loads_a_thousand_rows_on_scroll(chromium, served, monkeypatch):
    monkeypatch.setattr("dashboard.console.office_journal.utc_naive_now", lambda: NOW)
    await seed_many(cards=7, events=1000)
    page, screen, problems = await open_section(chromium, served, monkeypatch, "office-journal", 1280)
    rows = screen.locator(".jr-row")
    await rows.first.wait_for()
    assert await rows.count() < 500  # всё сразу не читается
    content = window(page, "office").locator(".content")
    for _ in range(40):
        await content.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        if await screen.get_by_text("Это все записи за 60 дней.").count():
            break
        await page.wait_for_timeout(150)
    assert await rows.count() == 1000
    keys = await rows.evaluate_all("nodes => nodes.map(n => n.dataset.key)")
    assert len(set(keys)) == 1000

    # возврат на экран добавляет новое сверху и не теряет прочитанное
    async with get_session() as db:
        db.add(Event(room="main", task_id="card-1", kind="done", agent="dot", at=NOW))
    await page.evaluate("location.hash = 'sla'")
    await page.evaluate("location.hash = 'office-journal'")
    await rows.first.filter(has_text="Задача выполнена").wait_for()
    assert await rows.count() == 1001

    # «Обновить» посреди списка: новое встаёт сверху, больше страницы сразу, а читаемая строка не сдвигается
    async with get_session() as db:
        db.add_all([Event(room="main", task_id="card-2", kind="progress", agent=letters("fresh", n), at=NOW) for n in range(300)])
    spot = await reading(content, 0.5)
    await window(page, "office").get_by_role("button", name="Обновить раздел").click()
    await expect(rows).to_have_count(1301)
    await stays(content, spot)
    keys = await rows.evaluate_all("nodes => nodes.map(n => n.dataset.key)")
    assert len(set(keys)) == 1301
    assert await rows.first.locator(".jr-who").inner_text() == "Freshln"
    # другой поиск читается заново
    await screen.get_by_label("Поиск по журналу работы").fill("freshl")
    await expect(rows).to_have_count(14)
    assert problems == []
    await page.context.close()


@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
async def test_work_journal_empty_and_failed(chromium, served, monkeypatch):
    page, screen, problems = await open_section(chromium, served, monkeypatch, "office-journal", 375)
    await screen.get_by_text("За 60 дней записей нет.").wait_for()
    await screen.get_by_text("За период событий нет").wait_for()
    assert not await screen.locator(".jr-table").is_visible()

    async def broken(route):
        await route.fulfill(status=503, content_type="application/json", body=json.dumps({"detail": "Журнал занят"}))

    await page.route(re.compile("/api/office/journal"), broken)
    await screen.get_by_label("Поиск по журналу работы").fill("dot")
    await screen.get_by_text("Журнал занят").wait_for()
    await screen.get_by_text("График недоступен").wait_for()
    await page.unroute(re.compile("/api/office/journal"))
    await screen.get_by_role("button", name="Повторить").click()
    await screen.get_by_text("Ничего не нашлось.").wait_for()
    assert [p for p in problems if "503" not in p] == []
    await page.context.close()


@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
async def test_timeline_is_compact_and_filters_the_existing_journal(chromium, served, monkeypatch):
    await seed_journal(monkeypatch)
    async with get_session() as db:
        db.add(Event(room="main", task_id="personal-card", kind="progress", agent="dot", at=NOW - timedelta(days=2)))
    page, screen, problems = await open_section(chromium, served, monkeypatch, "office-journal", 375)
    chart = screen.get_by_role("region", name="Активность по времени")
    bars = chart.locator(".jr-bar")
    await expect(chart.get_by_role("button", name="24 ч", exact=True)).to_have_attribute("aria-pressed", "true")
    await expect(bars).to_have_count(24)
    await expect(chart.get_by_text("5 событий")).to_be_visible()
    first = await page.evaluate("""() => performance.getEntriesByType('resource')
      .map(({ name }) => new URL(name)).find(({ pathname }) => pathname.endsWith('/office/journal/timeline'))
      ?.searchParams.get('period')""")
    assert first == "24h"
    await chart.get_by_role("button", name="7 д", exact=True).click()
    await expect(bars).to_have_count(7)
    await expect(chart.get_by_text("6 событий")).to_be_visible()
    assert 80 <= (await chart.bounding_box())["height"] <= 120
    assert await fits(page, screen)

    confirmed = chart.locator(".jr-bar:has(.jr-confirmed)").last
    await confirmed.focus()
    await expect(chart.locator(".jr-chart-help")).to_contain_text("Подтверждено")
    await confirmed.press("Enter")
    await expect(screen.locator(".jr-row")).to_have_count(5)
    search = screen.get_by_label("Поиск по журналу работы")
    await search.fill("отк принял")
    await expect(screen.locator(".jr-row")).to_have_count(1)
    await screen.get_by_role("button", name="Сбросить интервал").click()
    await expect(search).to_have_value("отк принял")
    await chart.get_by_role("button", name="30 д", exact=True).click()
    await expect(bars).to_have_count(30)
    assert await fits(page, screen) and problems == []
    await page.context.close()
