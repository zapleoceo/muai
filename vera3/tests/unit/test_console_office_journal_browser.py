"""Журналы Офиса в настоящем Chromium: общая таблица, подгрузка, поиск и подсказки правил."""

# ruff: noqa: F811
import json
import re
from datetime import timedelta

import pytest
import test_console_browser as browser_support
from playwright.async_api import expect
from sqlalchemy import update
from test_console_browser import (  # noqa: F401
    chromium,
    no_sideways_scroll,
    open_console,
    served,
    window,
)
from test_console_office_journal import NOW, seed_journal, seed_many
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_guards import OfficeGuardChangeRow as Change
from vera_shared.db.models_office_guards import OfficeGuardHitRow as Hit
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.policy.settings import list_guards
from vera_shared.timeutil import utc_naive_now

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
    await page.evaluate("location.hash = 'events'")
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
    assert not await screen.locator(".jr-table").is_visible()

    async def broken(route):
        await route.fulfill(status=503, content_type="application/json", body=json.dumps({"detail": "Журнал занят"}))

    await page.route(re.compile("/api/office/journal"), broken)
    await screen.get_by_label("Поиск по журналу работы").fill("dot")
    await screen.get_by_text("Журнал занят").wait_for()
    await page.unroute(re.compile("/api/office/journal"))
    await screen.get_by_role("button", name="Повторить").click()
    await screen.get_by_text("Ничего не нашлось.").wait_for()
    assert [p for p in problems if "503" not in p] == []
    await page.context.close()


async def seed_hints():
    """Закрытая, открытая, снова взятая карточка, три одинаковые подсказки подряд и платёж агента."""
    now = utc_naive_now()
    await list_guards()
    async with get_session() as db:
        # версия правил создана до записей: режим на момент записи берётся из истории
        await db.execute(update(Change).values(at=now - timedelta(days=9)))
        db.add_all([Task(room="main", task_id="closed-card", created_by="dot", status="done"),
                    Task(room="main", task_id=LONG, created_by="dot", title="очень длинное название карточки " * 6),
                    Task(room="main", task_id="taken-card", created_by="dot", status="in_progress",
                         lease_holder="claude", lease_until=now + timedelta(hours=1), last_progress_at=now)])
        rows = [("closed-card", "janitor_propose_close", "muai#7 влит и выкачен")] * 3
        rows += [(LONG, "janitor_propose_close", "muai#8 влит и выкачен"),
                 ("taken-card", "janitor_return_to_pool", "держатель claude пропал: аренда истекла 6 ч назад")]
        for n, (task, action, reason) in enumerate(rows):
            db.add(Hit(guard_key="task_janitor", mode="observe", room="main", task_id=task, actor="janitor",
                       action=action, would_block=False, data={"reason": reason}, at=now - timedelta(hours=5 - n)))
        db.add(Hit(guard_key="money_and_secrets", mode="observe", room="main", task_id="closed-card", actor="codex",
                   action="payment", would_block=True, data={"reason": "платёж — только руками владельца"},
                   at=now - timedelta(minutes=5)))




@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
@pytest.mark.parametrize("width", [320, 375, 1280, 1440])
async def test_rules_journal_says_what_happened(chromium, served, monkeypatch, width):
    await seed_hints()
    page, screen, problems = await open_section(chromium, served, monkeypatch, "events", width)
    await screen.get_by_text("сами правила ничего не меняют").wait_for()
    rows = screen.locator(".jr-row")
    text = [re.sub(r"\s+", " ", t) for t in await rows.all_inner_texts()]
    assert len(text) == 4
    assert "Правило «Деньги и секреты» против: платёж" in text[0] and "Только записано" in text[0]
    assert "Исполнитель пропал" in text[1] and "Исполнитель есть" in text[1]
    assert "карточку можно закрыть" in text[2] and "Ещё открыта" in text[2]
    assert "×3" in text[3] and "Карточка закрыта" in text[3]
    assert "очень длинное название" in text[2]
    shown = await screen.inner_text()
    for code in ("janitor", "money_and_secrets", "payment", "muai#"):
        assert code not in shown
    assert await fits(page, screen)

    await rows.last.locator(".jr-open").click()
    details = screen.locator(".jr-more")
    assert await details.locator("section").count() == 3
    assert "janitor_propose_close" in await details.inner_text()

    await screen.get_by_role("button", name="Требуют внимания: 1").click()
    assert await rows.count() == 1
    assert await rows.locator("a").get_attribute("href") == f"#task:main:{LONG}"
    assert await fits(page, screen)
    assert problems == []
    await page.context.close()


@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
async def test_rules_journal_empty_and_without_the_board(chromium, served, monkeypatch):
    page, screen, problems = await open_section(chromium, served, monkeypatch, "events", 1280)
    await screen.get_by_text("Правила пока ничего не заметили.").wait_for()
    await seed_hints()
    await page.route(re.compile("/api/queue/board"), lambda route: route.fulfill(status=503, body="{}"))
    await page.reload()
    await screen.get_by_text("Не удалось узнать, закрыты ли карточки.").wait_for()
    assert await screen.locator(".jr-row").count() == 4 - 1  # без итога две подсказки «закрыть» стоят рядом
    assert not await screen.get_by_text("Карточка закрыта").count()
    assert [p for p in problems if "503" not in p] == []
    await page.context.close()


@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
async def test_rules_journal_loads_older_hits(chromium, served, monkeypatch):
    await seed_hints()
    async with get_session() as db:
        db.add_all([Hit(guard_key="money_and_secrets", mode="observe", room="main", task_id=f"old-{n}", actor=letters("bot", n),
                        action="payment", would_block=True, data={"reason": "x"}, at=utc_naive_now()) for n in range(120)])
    page, screen, problems = await open_section(chromium, served, monkeypatch, "events", 1280)
    content = window(page, "office").locator(".content")
    rows = screen.locator(".jr-row")
    for _ in range(40):
        if await rows.count() == 124:
            break
        await content.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        await page.wait_for_timeout(150)
    assert await rows.count() == 124
    await screen.get_by_role("button", name="Требуют внимания: 1", exact=True).wait_for()

    # обновление: больше страницы новых записей сверху, дочитанные и место в списке остаются
    async with get_session() as db:
        db.add_all([Hit(guard_key="money_and_secrets", mode="observe", room="main", task_id=f"new-{n}", actor=letters("new", n),
                        action="payment", would_block=True, data={"reason": "x"}, at=utc_naive_now()) for n in range(70)])
        await db.execute(update(Task).where(Task.task_id == LONG).values(status="done"))
    spot = await reading(content, 0.4)
    await window(page, "office").get_by_role("button", name="Обновить раздел").click()
    await expect(rows).to_have_count(193)
    await stays(content, spot)
    assert await rows.first.locator(".jr-who").inner_text() == "Newcr"
    # итог дочитанной подсказки тоже свежий: она встала в одну строку с такими же закрытыми
    await screen.get_by_role("button", name="Требуют внимания: 0", exact=True).wait_for()

    # настройки правил раскрываются без потери записей
    await content.evaluate("el => { el.scrollTop = 0; }")
    await screen.get_by_role("button", name="Настроить правила").click()
    await window(page, "office").get_by_role("button", name="Обновить раздел").click()
    await expect(screen.get_by_role("button", name="Настроить правила")).to_have_attribute("aria-expanded", "true")
    await expect(rows).to_have_count(193)
    assert problems == []
    await page.context.close()
