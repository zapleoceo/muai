"""Вопросы Финансиста в Chromium: на экране один вопрос, ответ запоминается, следующий вопрос появляется после ответа."""
import pytest
import test_console_browser as browser
from dashboard.console.financier import suggestions
from financier_support import sql
from sqlalchemy import text
from test_finance_feed import ROWS
from test_financier_owner_queue import TEN, seed_queue
from vera_shared.finance import explain_owner_rules

chromium = browser.chromium
served = browser.served
MARK = "Запомнить для таких же"


async def _panel(page):
    view = browser.window(page, "finance").locator(".fin-page")
    await view.get_by_role("button", name="Вопросы", exact=True).click()
    return view, view.locator(".fin-questions")


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375, 1280])
async def test_owner_sees_one_question_and_the_next_after_his_answer(served, chromium, sqlite_db, monkeypatch, width):
    await seed_queue(sqlite_db, TEN, monkeypatch)
    page, errors = await browser.open_console(chromium, served, max(width, 375), "#finance")
    try:
        await page.set_viewport_size({"width": width, "height": 740})
        _, panel = await _panel(page)
        asked = panel.locator(".fin-question")
        await asked.wait_for()
        assert await asked.count() == 1 and await panel.get_by_role("heading").inner_text() == "Вопросы Финансиста · 8"
        words = asked.locator(".fin-question-text")
        assert "Shop One: 3 платежа" in await words.inner_text()
        assert await words.evaluate("e => e.scrollHeight <= e.clientHeight + 1 && e.scrollWidth <= e.clientWidth + 1")
        assert await asked.locator(".fin-question-op").count() == 3 and await asked.locator(".fin-question-op input").count() == 0
        assert await asked.get_by_label(MARK).is_checked()  # ответ запоминается без действий владельца
        first = await asked.get_attribute("data-question")
        await browser.shot(page, f"fin-questions-{width}")
        await asked.get_by_role("button", name="Транспорт").click()
        await panel.get_by_text("О таких же операциях больше не спрошу").wait_for()
        async with sqlite_db() as s:
            done = (await s.execute(text(
                "SELECT id FROM fin_transactions WHERE explained_by='owner' ORDER BY id"))).scalars().all()
        assert list(done) == [1, 4, 9]
        assert [(r.pattern, r.explanation) for r in await explain_owner_rules.rules()] == [("shop one", "Транспорт")]
        await panel.get_by_role("heading").get_by_text("· 7").wait_for()
        assert await asked.count() == 1 and await asked.get_attribute("data-question") != first
        await panel.get_by_text("Ещё вопросов: 6").wait_for()
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.close()


@pytest.mark.asyncio
async def test_an_answer_about_this_operation_only_makes_no_rule(served, chromium, sqlite_db, monkeypatch):
    await seed_queue(sqlite_db, [(1, 1, "statement", 1, "70", "Іван Зразок", "unknown"),
                                 (2, 1, "statement", 2, "-9", "Card *1234", "unknown")], monkeypatch)
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        _, panel = await _panel(page)
        asked = panel.locator(".fin-question")
        await asked.get_by_text("от Іван Зразок").wait_for()
        above = await asked.locator(".fin-feed-next").bounding_box()
        chip = await asked.get_by_role("button", name="Доход").bounding_box()
        assert above["y"] + above["height"] <= chip["y"]  # отметка видна раньше кнопок, которые отвечают сразу
        await asked.get_by_label(MARK).uncheck()
        await asked.get_by_role("button", name="Доход").click()
        await panel.get_by_text("Записано.", exact=True).wait_for()
        assert await explain_owner_rules.rules() == []
        await asked.get_by_text("Card *1234").first.wait_for()
        assert await asked.get_by_label(MARK).count() == 0  # получатель не назван, правила не бывает
        await asked.get_by_role("button", name="Не знаю").click()
        assert await sql(sqlite_db, "SELECT count(*) FROM financier_suggestions") == [(0,)]  # первое нажатие ничего не решает
        await asked.get_by_role("button", name="Больше не спрашивать").click()
        await panel.get_by_text("Вопросов нет.", exact=True).wait_for()
        assert not errors
    finally:
        await page.close()


@pytest.mark.asyncio
async def test_a_guess_is_confirmed_or_declined_in_one_press(served, chromium, sqlite_db, monkeypatch):
    await seed_queue(sqlite_db, [(1, 1, "card", 1, "-5", "Shop One", "unknown"),
                                 (2, 1, "card", 2, "-6", "Shop Two", "unknown")], monkeypatch)
    for ident, guess in ((1, "Продукты"), (2, "Подарки")):
        await suggestions.suggest("explanation", str(ident), {"explanation": guess}, tx_id=ident)
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        _, panel = await _panel(page)
        asked = panel.locator(".fin-question")
        await asked.get_by_text("Похоже, это «Продукты». Верно?").wait_for()
        await asked.get_by_role("button", name="Да", exact=True).click()
        await asked.get_by_text("Похоже, это «Подарки». Верно?").wait_for()
        assert await sql(sqlite_db, "SELECT explanation FROM fin_transactions WHERE id = 1") == [("Продукты",)]
        await asked.get_by_role("button", name="Нет, это другое").click()
        await asked.get_by_text("получатель Shop Two. На что это?").wait_for()
        assert await sql(sqlite_db, "SELECT status FROM financier_suggestions WHERE tx_id = 2") == [("rejected",)]
        assert not errors
    finally:
        await page.close()


LAYOUT = """list => {
  const box = e => e.getBoundingClientRect(), bad = [], frame = box(list);
  for (const row of list.querySelectorAll('label')) {
    const [tick, words] = [box(row.querySelector('input')), box(row.querySelector('span'))];
    if (tick.right > words.left || tick.top > words.bottom || tick.bottom < words.top || tick.width > 20) bad.push(row.innerText);
    if (box(row).height < 44) bad.push('low row ' + row.innerText);
  }
  for (const b of list.querySelectorAll(':is(.fin-feed-choose, .fin-feed-bar) button')) {
    const s = getComputedStyle(b);
    if (box(b).height < 44 || parseFloat(s.borderTopWidth) < 1 || parseFloat(s.paddingLeft) < 8) bad.push(b.innerText);
  }
  for (const e of list.querySelectorAll('*')) if (box(e).right > frame.right + 1) bad.push('wide ' + e.className);
  return bad;
}"""


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_long_names_keep_the_mark_and_buttons_in_place(served, chromium, sqlite_db, monkeypatch, width):
    long = "ТОВ «Очень длинное название получателя платежа без сокращений»"
    await seed_queue(sqlite_db, [(n, 1, "statement", n, "-1234567.89", long, "unknown") for n in range(1, 31)]
                     + [(31, 1, "statement", 31, "-50", "PAYMENT" * 9, "unknown")], monkeypatch)
    page, errors = await browser.open_console(chromium, served, max(width, 375), "#finance")
    try:
        await page.set_viewport_size({"width": width, "height": 740})
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True})  # палец: цель 44 px
        view, panel = await _panel(page)
        asked = panel.locator(".fin-question")
        await asked.wait_for()
        assert await asked.locator(".fin-question-op").count() == 30
        assert await page.evaluate("matchMedia('(pointer: coarse)').matches")
        assert await asked.evaluate(LAYOUT) == []
        await view.get_by_role("button", name="Баланс", exact=True).click()
        await view.get_by_role("button", name="Разобрать").first.click()  # варианты ответа под строкой
        feed = view.get_by_role("region", name="История транзакций")
        assert await feed.get_by_role("button", name="Готово").count() == 1
        assert await feed.get_by_label(MARK).is_checked()
        assert await feed.evaluate(LAYOUT) == []
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.close()


@pytest.mark.asyncio
async def test_missing_journal_is_not_shown_as_no_questions(served, chromium, sqlite_db, monkeypatch):
    await seed_queue(sqlite_db, ROWS, monkeypatch)
    async with sqlite_db() as s:
        await s.execute(text("DROP TABLE financier_suggestions"))
        await s.commit()
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        _, panel = await _panel(page)
        await panel.get_by_text("вопросы неизвестны").wait_for()
        assert not errors
    finally:
        await page.close()
