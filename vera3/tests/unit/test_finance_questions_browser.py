"""Вопросы Финансиста в Chromium: весь текст и все операции на экране, ответ только по выбранным, отказ в два нажатия."""
import pytest
import test_console_browser as browser
from dashboard.console.finance import scope
from dashboard.console.financier import suggestions
from financier_support import create_tables, sql
from sqlalchemy import text
from test_finance_feed import REFS, ROWS, seed
from test_financier_owner_rules import F5
from vera_shared.finance import explain_owner_rules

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
        await view.get_by_role("button", name="Вопросы", exact=True).click()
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
        assert await group.locator(".fin-question-op input").count() == 2
        assert await panel.locator("[data-kind=event_link]").count() == 0
        await view.get_by_role("button", name="Предложения", exact=True).click()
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
async def test_applied_proposal_can_be_confirmed_in_the_panel(served, chromium, sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setenv("FINANCE_EXPLAIN", "off")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, [(2, 1, "card", 2, "-6", "Shop One", "explained")])
    await sql(sqlite_db, F5[0])
    await sql(sqlite_db, "UPDATE fin_transactions SET explanation='Продукты', explained_by='owner',"
                         " explained_at=CURRENT_TIMESTAMP WHERE id=2")
    await sql(sqlite_db, "INSERT INTO fin_explain_rules (id, pattern, explanation, account_id, exact, source_ref)"
                         " VALUES (1, 'shop one', 'Продукты', 1, true, 'tx:1@owner')")
    await suggestions.suggest("explanation", "owner_rule:1:2", {"source": "owner_rule", "rule_id": 1, "version": 1,
                                                                 "answer": "tx:1@owner", "explanation": "Продукты"}, tx_id=2)
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Предложения", exact=True).click()
        panel = view.locator(".fin-questions")
        item = panel.locator("[data-kind=explanation]")
        confirm = item.get_by_role("button", name="Подтвердить применение")
        await confirm.wait_for()
        assert await item.get_by_role("button", name="Не подходит").count() == 0
        async with page.expect_request(lambda req: req.method == "POST" and req.url.endswith("/confirm-applied")) as sent:
            await confirm.click()
        assert set((await sent.value).post_data_json) == {"seen", "applied"}
        await panel.get_by_text("Применение подтверждено", exact=True).wait_for()
        await item.wait_for(state="detached")
        assert await sql(sqlite_db, "SELECT status, decided_by FROM financier_suggestions") == [("accepted", "owner:applied")]
        assert not errors
    finally:
        await page.close()


@pytest.mark.asyncio
async def test_only_the_visible_mark_makes_a_rule(served, chromium, sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, [(1, 3, "card", 1, "-5", "Shop One", "unknown"), (2, 3, "card", 2, "-6", "Shop One", "unknown"),
                           (3, 1, "statement", 3, "70", "Іван Зразок", "unknown"),
                           (4, 1, "statement", 4, "80", "Іван Зразок", "unknown"),
                           (5, 1, "statement", 5, "-9", "Card *1234", "unknown")])
    async with sqlite_db() as s:
        await s.execute(text(F5[0]))
        await s.commit()
    await create_tables()
    for name, ids in (("shop", [1, 2]), ("person", [3, 4]), ("number", [5])):
        await suggestions.suggest("question", "text:" + name, {"question": name, "tx_ids": ids})
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Вопросы", exact=True).click()
        panel = view.locator(".fin-questions")
        shop, person, number = (panel.locator(".fin-question", has_text=name) for name in ("Shop One", "Іван Зразок", "Card *1234"))
        mark = "И для следующих таких же"
        await shop.wait_for()
        assert await number.get_by_label(mark).count() == 0  # получатель не назван, правила не бывает
        assert not await shop.get_by_label(mark).is_checked()
        for group in (shop, person):
            await group.get_by_role("button", name="Выбрать все").click()
        assert await shop.get_by_label(mark).is_checked()  # магазин и вся группа
        assert not await person.get_by_label(mark).is_checked()
        above = await shop.locator(".fin-feed-next").bounding_box()
        chip = await shop.get_by_role("button", name="Дом и быт").bounding_box()
        assert above["y"] + above["height"] <= chip["y"]  # отметка видна раньше кнопок, которые отвечают сразу
        await browser.shot(page, "fin-questions-future")
        await person.locator(".fin-question-op input").nth(1).click()  # ответ об одном переводе
        await person.get_by_role("button", name="Доход").click()
        await panel.get_by_text("Записано операций: 1", exact=True).wait_for()
        assert await explain_owner_rules.rules() == []
        await shop.get_by_role("button", name="Дом и быт").click()
        await panel.get_by_text("Следующие такие же Вера разберёт так же").wait_for()
        assert [(r.pattern, r.explanation) for r in await explain_owner_rules.rules()] == [("shop one", "Дом и быт")]
        await person.locator(".fin-question-op input").check()
        assert not await person.get_by_label(mark).is_checked()
        await person.get_by_label(mark).check()
        await person.get_by_role("button", name="Перевод между своими").click()
        await person.wait_for(state="detached")
        assert {r.pattern for r in await explain_owner_rules.rules()} == {"shop one", "іван зразок"}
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
async def test_long_list_keeps_ticks_and_buttons_in_place(served, chromium, sqlite_db, monkeypatch, width):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    names = ["Neko", "ТОВ «Очень длинное название получателя платежа без сокращений»", "PAYMENT" * 9]
    await seed(sqlite_db, [(n, 1, "statement", n, "-1234567.89" if n % 3 else "-50", names[n % 3], "unknown")
                           for n in range(1, 85)])
    await create_tables()
    groups = [list(range(1, 31))] + [[n, n + 1] for n in range(31, 85, 2)]
    for n, group in enumerate(groups):
        await suggestions.suggest("question", f"text:{n}", {"question": "Что это за операции?", "tx_ids": group})
    page, errors = await browser.open_console(chromium, served, max(width, 375), "#finance")
    try:
        await page.set_viewport_size({"width": width, "height": 740})
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True})  # палец: цель 44 px
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Вопросы", exact=True).click()
        rows = view.locator(".fin-question-list")
        await rows.wait_for()
        assert await rows.locator(".fin-question").count() == len(groups)
        assert await rows.locator(".fin-question-op input").count() == 84
        assert await page.evaluate("matchMedia('(pointer: coarse)').matches")
        assert await rows.evaluate(LAYOUT) == []
        await view.get_by_role("button", name="Баланс", exact=True).click()
        await view.get_by_role("button", name="Разобрать").first.click()  # варианты ответа под строкой
        feed = view.get_by_role("region", name="История транзакций")
        assert await feed.get_by_role("button", name="Готово").count() == 1
        assert await feed.evaluate(LAYOUT) == []
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.close()


@pytest.mark.asyncio
async def test_missing_journal_is_not_shown_as_no_questions(served, chromium, sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    async with sqlite_db() as s:
        await s.execute(text("DROP TABLE financier_suggestions"))
        await s.commit()
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Вопросы", exact=True).click()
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
    await suggestions.ask_owner(2, {"question": "Слова модели", "similar": {"tx_ids": [2]}})
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Вопросы", exact=True).click()
        panel = view.locator(".fin-questions")
        await panel.get_by_text("За что это?").wait_for()
        await suggestions.ask_owner(2, {"question": "Слова модели", "similar": {"tx_ids": [2, 3]}})
        await panel.get_by_role("button", name="Не отвечать").click()
        await panel.get_by_role("button", name="Закрыть без ответа").click()
        await panel.get_by_text("2 списания").wait_for()
        await panel.get_by_text("изменился, пока вы его читали").wait_for()
        assert await panel.get_by_text("Слова модели").count() == 0
        assert await suggestions.count("question") == 1
        assert len(errors) <= 1  # сам ответ 409 браузер пишет в консоль
    finally:
        await page.close()
