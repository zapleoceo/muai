"""Страница Wiki в Chromium: список, тема, источник, поиск и пустое состояние на выдуманных данных."""
# ruff: noqa: F811
from __future__ import annotations

import asyncio
import re
from base64 import b64encode
from io import BytesIO

import pytest
from dashboard.auth import OWNER_ID
from PIL import Image
from sqlalchemy import update
from test_console_browser import (  # noqa: F401
    chromium,
    go,
    no_sideways_scroll,
    open_console,
    served,
    shot,
    window,
)
from test_console_vera_browser import no_stray_words, pane
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.graph.repo import upsert_entity
from vera_shared.knowledge.attachments import PHOTO_SECTION
from vera_shared.knowledge.entity_keys import entity_key
from wiki_kit import add_entity, add_event, add_fact, add_relation, knowledge_tables

pytestmark = pytest.mark.asyncio


async def _seed() -> None:
    await knowledge_tables()
    anna = await add_entity("Анна Примерова")
    boris = await add_entity("Борис Константинопольский-Образцов")
    cafe = await add_entity("Кафе «Волна»", "organization")
    await add_relation(anna, boris, await add_event("a", "Анна назначила Бориса старшим смены"),
                       "Анна руководит Борисом на смене", predicate="boss_of")
    await add_relation(anna, cafe, await add_event("b", days=2), "Анна работает в кафе", predicate="works_at")
    await add_relation(boris, cafe, None, "без события", predicate="works_at")
    await add_fact(entity_key(cafe), await add_event("c", days=1), "1 200 000", key="c", unit="VND", attribute="сумма",
                   status="confirmed")


@pytest.mark.parametrize(("width", "dark"), [(375, False), (375, True), (1280, False), (1280, True)])
async def test_topics_topic_source_and_search(served, chromium, width, dark):
    await _seed()
    page, problems = await open_console(chromium, served, width)
    theme = "dark" if dark else "light"
    await go(page, "vera", "vera-wiki")
    view = pane(page, "vera-wiki")
    await view.get_by_text("3 темы", exact=True).wait_for()
    await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
    assert await page.evaluate("getComputedStyle(document.body).colorScheme") == theme
    await view.get_by_text("Без исходного события: 1.").wait_for()
    await shot(page, f"wiki-list-{width}-{theme}")
    await view.get_by_role("button", name=re.compile("^Анна Примерова")).click()
    await view.get_by_role("heading", name="Анна Примерова").wait_for()
    assert await view.locator(".wiki-facts > li").count() == await view.locator(".wiki-source").count() == 2
    assert await no_sideways_scroll(page) and await no_stray_words(page)
    content = window(page, "vera").locator(".content")
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"wiki-topic-{width}-{theme}")
    await view.locator(".wiki-source").first.click()
    card = window(page, "vera").locator(".inspector")
    await card.get_by_text("Анна назначила Бориса старшим смены").wait_for()
    await card.get_by_role("button", name="Закрыть карточку").click()
    await view.get_by_role("button", name="Кафе «Волна»").click()
    await view.get_by_text("1 200 000 VND").wait_for()
    await view.get_by_text("подтверждён", exact=True).wait_for()
    await view.get_by_role("button", name="Все темы").click()
    await view.get_by_label("Поиск по Wiki").fill("смене")
    await view.get_by_text("2 темы", exact=True).wait_for()
    await view.get_by_label("Поиск по Wiki").fill("ничего такого")
    await view.get_by_text("Ничего не нашлось.").wait_for()
    assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
async def test_the_unverified_are_apart_and_wait_for_a_verdict(served, chromium, width):
    await knowledge_tables()
    cafe = await add_entity("Кафе «Волна»", "organization")
    for n, status in enumerate(("proposed", "proposed", "rejected")):
        await add_fact(entity_key(cafe), await add_event(f"k{n}", f"Событие {n}", days=n), f"кандидат {n}", key=f"k{n}",
                       attribute="решение", status=status)
    page, problems = await open_console(chromium, served, width)
    sent = []

    async def verdict(route):
        if route.request.method == "POST":
            sent.append(route.request.post_data_json)
            await route.fulfill(json={"ok": True, "status": "подтверждён"})
        else:
            await route.continue_()

    await page.route(re.compile("/api/vera/wiki-candidates"), verdict)
    await go(page, "vera", "vera-wiki")
    view = pane(page, "vera-wiki")
    await view.get_by_text("Фактов с источниками пока нет.").wait_for()
    await view.get_by_role("button", name="Непроверенные").click()
    rows = view.locator(".wiki-facts > li")
    await rows.nth(1).wait_for()
    assert await rows.count() == await view.locator(".wiki-source").count() == 2
    assert await no_sideways_scroll(page) and await no_stray_words(page)
    await shot(page, f"wiki-candidates-{width}")
    await rows.nth(0).get_by_role("button", name="Подтвердить").click()
    await rows.nth(1).wait_for(state="detached")
    assert [(b["version"], b["confirm"]) for b in sent] == [(1, True)] and await rows.count() == 1
    await view.get_by_label("Какие показать").select_option("1")
    await view.get_by_text("кандидат 2", exact=True).wait_for()
    assert await view.get_by_role("button", name="Отклонить").count() == 0
    await view.get_by_role("button", name="Все темы").click()
    await view.get_by_label("Поиск по Wiki").wait_for()
    assert problems == []


async def test_a_confirmed_fact_is_recalled_from_its_page(served, chromium):
    await knowledge_tables()
    cafe = await add_entity("Кафе «Волна»", "organization")
    await add_fact(entity_key(cafe), await add_event("k"), "ошибка", key="k", status="confirmed")
    page, problems = await open_console(chromium, served, 375)
    sent = []

    async def verdict(route):
        sent.append(route.request.post_data_json)
        await route.fulfill(json={"ok": True, "status": "отклонён"})

    await page.route(re.compile("/api/vera/wiki-candidates"), verdict)
    await go(page, "vera", "vera-wiki")
    view = pane(page, "vera-wiki")
    await view.get_by_role("button", name=re.compile("^Кафе")).click()
    await view.get_by_role("button", name="Отозвать").click()
    await view.get_by_label("Поиск по Wiki").wait_for()
    assert [(b["version"], b["confirm"]) for b in sent] == [(1, False)] and problems == []


async def test_empty_wiki_says_so(served, chromium):
    await knowledge_tables()
    page, problems = await open_console(chromium, served, 375)
    await go(page, "vera", "vera-wiki")
    await pane(page, "vera-wiki").get_by_text("Фактов с источниками пока нет.").wait_for()
    assert await no_stray_words(page) and problems == []


async def _many(count: int) -> None:
    await knowledge_tables()
    anna = await add_entity("Анна Примерова")
    for n in range(count):
        other = await add_entity(f"Человек {n:02}")
        await add_relation(anna, other, await add_event(f"e{n}", days=n), f"факт {n}")


async def _slow(page, seconds: float) -> None:
    async def later(route):
        await asyncio.sleep(seconds)
        await route.continue_()

    await page.route(re.compile("/api/vera/wiki"), later)


async def test_a_failed_next_page_is_retried_without_repeats(served, chromium):
    await _many(51)
    page, _ = await open_console(chromium, served, 1280)
    await go(page, "vera", "vera-wiki")
    view = pane(page, "vera-wiki")
    await view.get_by_role("button", name=re.compile("^Анна Примерова")).first.click()
    facts, retry = view.locator(".wiki-facts > li"), view.get_by_role("button", name="Повторить")
    await facts.first.wait_for()
    assert await facts.count() == 50
    broken = re.compile("offset=50")
    await page.route(broken, lambda route: route.fulfill(status=500, body="{}"))
    await view.locator(".wiki-more button").click()
    await retry.click()
    await retry.wait_for()
    await page.unroute(broken)
    await retry.click()
    await facts.nth(50).wait_for()
    assert (await facts.count(), await retry.count(), await view.locator(".wiki-more button").count()) == (51, 0, 0)


async def test_a_topic_opened_while_typing_does_not_hang(served, chromium):
    """Поиск уходит через 250 мс после ввода: ни он не отменяет тему, ни тема — его."""
    await _many(3)
    page, _ = await open_console(chromium, served, 1280)
    await go(page, "vera", "vera-wiki")
    view = pane(page, "vera-wiki")
    await view.get_by_text("4 темы", exact=True).wait_for()
    await _slow(page, 0.4)
    await view.get_by_label("Поиск по Wiki").fill("Человек 01")
    await view.locator(".wiki-topics button").first.click()
    await view.locator(".wiki-facts > li").first.wait_for()
    await view.get_by_role("button", name="Все темы").click()
    await view.get_by_text("2 темы", exact=True).wait_for()
    assert await view.locator(".wiki-topics > li").count() == 2


async def test_a_search_still_running_finishes_behind_the_topic(served, chromium):
    await _many(3)
    page, _ = await open_console(chromium, served, 1280)
    await go(page, "vera", "vera-wiki")
    view = pane(page, "vera-wiki")
    await view.get_by_text("4 темы", exact=True).wait_for()
    await _slow(page, 0.8)
    async with page.expect_request(re.compile("vera/wiki\\?q=%D0")):
        await view.get_by_label("Поиск по Wiki").fill("Человек 01")
    await view.locator(".wiki-topics button").first.click()
    await view.get_by_role("button", name="Все темы").click()
    await view.get_by_text("2 темы", exact=True).wait_for()
    assert await view.locator(".wiki-topics > li").count() == 2


async def test_the_next_page_button_goes_away_with_the_old_query(served, chromium):
    await _many(51)
    page, _ = await open_console(chromium, served, 1280)
    await go(page, "vera", "vera-wiki")
    view = pane(page, "vera-wiki")
    more = view.get_by_role("button", name="Показать ещё")
    await more.wait_for()
    await _slow(page, 0.8)
    async with page.expect_request(re.compile("vera/wiki\\?q=%D0")):
        await view.get_by_label("Поиск по Wiki").fill("Человек 01")
    assert await more.count() == 0
    await view.get_by_text("2 темы", exact=True).wait_for()
    assert await view.locator(".wiki-topics > li").count() == 2


@pytest.mark.parametrize("width", [375, 1280])
async def test_photo_section_on_the_owner_page(served, chromium, monkeypatch, width):
    """С «Про меня»: создать раздел, прикрепить файл и ссылку события, увидеть и отвязать."""
    await knowledge_tables()
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER_ID))
    await upsert_entity(type="person", name="Анна Примерова", source="telegram", identifier=f"user:{OWNER_ID}")
    event = await add_event("photo", "Образец https://example.invalid/look")
    picture = BytesIO()
    Image.new("RGB", (8, 8), "teal").save(picture, "PNG")
    async with get_session() as s:
        await s.execute(update(EventRow).where(EventRow.id == event).values(content_extra={"attachments": [
            {"name": "образец.png", "mime": "image/png", "b64": b64encode(picture.getvalue()).decode()}]}))
    page, problems = await open_console(chromium, served, width, "#family-tree")
    view = pane(page, "vera-wiki")
    create = view.get_by_role("button", name=f"Создать раздел «{PHOTO_SECTION}»")
    await create.click()
    await view.get_by_role("heading", name=PHOTO_SECTION).wait_for()
    assert await create.count() == 0
    dialog, rows = page.locator("dialog[open]"), view.locator(".wiki-files > li")
    for count, what in ((1, ""), (2, "link:")):
        await view.get_by_role("button", name="Прикрепить", exact=True).click()
        await dialog.get_by_label("Номер события").fill(str(event))
        await dialog.locator("select").select_option(what)
        await dialog.get_by_label("Подпись").fill("Для примера")
        await dialog.get_by_role("button", name="Прикрепить", exact=True).click()
        await rows.nth(count - 1).wait_for()
    image = rows.first.locator("img")
    await image.scroll_into_view_if_needed()
    await image.evaluate("img => img.decode()")
    assert await image.evaluate("img => img.naturalWidth") == 8
    link = rows.nth(1).get_by_role("link", name="example.invalid")
    assert await link.get_attribute("target") == "_blank"
    assert await no_sideways_scroll(page) and await no_stray_words(page)
    await shot(page, f"wiki-photo-section-{width}")
    await rows.first.get_by_role("button", name="Отвязать").click()
    await rows.nth(1).wait_for(state="detached")
    assert await view.locator(".wiki-files img").count() == 0 and problems == []
