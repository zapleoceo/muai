"""Вопросы Финансиста в Chromium: весь текст и все операции на экране, ответ только по выбранным, отказ в два нажатия."""
import pytest
import test_console_browser as browser
from dashboard.console.finance import scope
from dashboard.console.financier import suggestions
from financier_support import create_tables
from sqlalchemy import text
from test_finance_feed import REFS, ROWS, seed

chromium = browser.chromium
served = browser.served


async def refs():
    return REFS


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375, 1280])
async def test_owner_reads_and_answers_only_what_he_picked(served, chromium, sqlite_db, monkeypatch, width):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    await create_tables()
    tail = "последнее слово вопроса"
    await suggestions.suggest("question", "text:a", {"question": "Что это? " + "операция, " * 80 + tail,
                                                     "tx_ids": [2, 3, 8]})
    await suggestions.suggest("event_link", "4:77", {"excerpt": "Письмо о доходе"}, tx_id=4, target_id=77)
    page, errors = await browser.open_console(chromium, served, max(width, 375), "#finance")
    try:
        await page.set_viewport_size({"width": width, "height": 740})
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Транзакции").click()
        panel = view.locator(".fin-questions")
        group = panel.locator("[data-kind=question]")
        await group.wait_for()
        words = group.locator(".fin-question-text")
        assert (await words.inner_text()).endswith(tail)
        assert await words.evaluate("e => e.scrollHeight <= e.clientHeight + 1 && e.scrollWidth <= e.clientWidth + 1")
        assert await group.locator(".fin-question-op").count() == 3
        # из нескольких заранее не выбрано ничего
        assert await group.locator("input:checked").count() == 0
        assert await group.get_by_role("button", name="Транспорт").is_disabled()
        first = group.locator(".fin-question-op input").nth(0)
        await first.focus()
        await page.keyboard.press("Space")
        assert await group.locator("input:checked").count() == 1
        assert await page.evaluate("document.activeElement.type") == "checkbox"
        await browser.shot(page, f"fin-questions-{width}")
        await group.get_by_role("button", name="Транспорт").click()
        await panel.get_by_text("Записано операций: 1").wait_for()
        async with sqlite_db() as s:
            done = (await s.execute(text(
                "SELECT id FROM fin_transactions WHERE explained_by='owner' ORDER BY id"))).scalars().all()
        assert list(done) == [2]
        assert await group.locator("input[type=checkbox]").count() == 2
        link = panel.locator("[data-kind=event_link]")
        assert await link.locator("input").count() == 0
        await link.get_by_role("button", name="Не подходит").click()
        assert await suggestions.count("event_link") == 1  # первое нажатие ничего не закрывает
        await link.get_by_role("button", name="Закрыть без ответа").click()
        await panel.get_by_text("Закрыто без ответа").wait_for()
        assert await suggestions.count("event_link") == 0
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.close()


@pytest.mark.asyncio
async def test_missing_journal_is_not_shown_as_no_questions(served, chromium, sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Транзакции").click()
        await view.locator(".fin-questions").get_by_text("вопросы неизвестны").wait_for()
        assert not errors
    finally:
        await page.close()


@pytest.mark.asyncio
async def test_question_that_changed_on_the_server_is_not_closed_from_an_old_screen(
        served, chromium, sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    await create_tables()
    await suggestions.ask_owner(2, {"question": "Прежний вопрос"})
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Транзакции").click()
        panel = view.locator(".fin-questions")
        await panel.get_by_text("Прежний вопрос").wait_for()
        await suggestions.ask_owner(2, {"question": "Новый вопрос"})
        await panel.get_by_role("button", name="Не отвечать").click()
        await panel.get_by_role("button", name="Закрыть без ответа").click()
        await panel.get_by_text("Новый вопрос").wait_for()
        await panel.get_by_text("изменился, пока вы его читали").wait_for()
        assert await suggestions.count("question") == 1
        assert len(errors) <= 1  # сам ответ 409 браузер пишет в консоль
    finally:
        await page.close()
