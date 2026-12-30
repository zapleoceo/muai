"""Число в меню Финансов — это длина того же списка, который откроет владелец. Данные выдуманы."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console.finance import (
    budget_agent,
    bybit_sync,
    ledger,
    letter_cache,
    letter_extract,
    review_queue,
    scope,
)
from dashboard.console.financier import suggestions
from dashboard.console.studio_team import state as st
from financier_support import create_tables, ddl, sql
from sqlalchemy import update
from test_finance import URL, entry, write
from test_finance_bybit_sync import ACCOUNTS, EDITS, FEED
from test_finance_feed import REFS, ROWS, seed
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

chromium, served = browser.chromium, browser.served
pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')


@pytest.fixture
def builds(monkeypatch):
    """Сколько раз очередь собиралась заново."""
    seen, collect = [], review_queue._collect

    async def counted(month):
        seen.append(month)
        return await collect(month)

    monkeypatch.setattr(review_queue, "_collect", counted)
    return seen


async def letters(*texts, start=0):
    today = ledger.today()
    async with get_session() as db:
        db.add_all([EventRow(source="gmail", project="personal", account="fixture", source_event_id=f"q{start + n}",
                             occurred_at=datetime(today.year, today.month, today.day, 3), content_text=text,
                             triage_status="done") for n, text in enumerate(texts)])


async def journal(key, **fields):
    record = ledger.Record(**{**entry(day=ledger.today().isoformat()), **fields})
    await st.edit(ledger.STORE, key, 0, {**record.clean(), "source": "Fixture"})


async def counts(c):
    return (await c.get(URL + "/queue/counts")).json()


async def opened(c):
    return [r for r in (await c.get(URL + "/queue")).json()["items"] if r["open"]]


async def test_number_covers_the_whole_queue_once(sqlite_db):
    """Больше страницы писем (200) и страницы обзора (500), без повторов, отказов и решённого."""
    old = (ledger.today() - timedelta(days=40)).isoformat()
    async with st.atomic():
        for n in range(510):
            await journal(f"done-{n}", title=f"Учтено {n}")
        await journal("gap", day=old, payer="unknown")  # за пределами первой страницы обзора
        await journal("series", kind="bill", day=(ledger.today() - timedelta(days=70)).isoformat(), repeat="monthly", account_owner="unknown",
                      payments={(ledger.today() - timedelta(days=d)).isoformat()[:7]: old for d in (70, 40)})
    await letters(*[f"Transaction {n + 1} USD" for n in range(205)], "Payment declined 7 USD")
    async with client(console_app()) as c:
        number, rows = (await counts(c))["review"], await opened(c)
        assert number == len(rows) == len({r["id"] for r in rows}) == 207
        assert {"gap", "series"} <= {r["id"] for r in rows}
        first = rows[0]
        await write(c, entry(day=first["day"], amount=first["amount"], currency=first["currency"], separate=True), first["id"])
        assert (await counts(c))["review"] == len(await opened(c)) == 206


async def test_queue_is_rebuilt_only_when_something_changed(sqlite_db, builds):
    await letters("Transaction 11 USD")
    async with client(console_app()) as c:
        assert (await counts(c))["review"] == 1
        await counts(c)
        await letters("Просто письмо", start=50)  # без суммы: в очередь не попадёт, пересобирать нечего
        assert len(await opened(c)) == 1 and len(builds) == 1
        await letters("Transaction 12 USD", start=1)
        assert (await counts(c))["review"] == 2 and len(builds) == 2
        async with get_session() as db:  # правка письма без новой строки
            await db.execute(update(EventRow).where(EventRow.source_event_id == "q0").values(content_text="Нет сумм"))
        assert (await counts(c))["review"] == 1 and len(builds) == 3
        row, = await opened(c)
        saved = await write(c, entry(archived=True, day=row["day"]), row["id"])
        assert (await counts(c))["review"] == 0
        await c.post(f"{URL}/{row['id']}/undo", json={"rev": saved["rev"]})
        assert (await counts(c))["review"] == 1


async def test_letter_edit_with_same_count_is_seen_after_expiry(
    sqlite_db, builds, monkeypatch,
):
    await letters("Transaction 11 USD")
    async with client(console_app()) as c:
        assert {r["amount"] for r in await opened(c)} == {"11"}
        async with get_session() as db:
            await db.execute(update(EventRow).where(
                EventRow.source_event_id == "q0"
            ).values(content_text="Transaction 12 USD"))
        assert {r["amount"] for r in await opened(c)} == {"11"}
        assert len(builds) == 1
        monkeypatch.setattr(review_queue, "MAX_AGE_S", 0)
        assert {r["amount"] for r in await opened(c)} == {"12"}
        assert len(builds) == 2


async def test_reading_the_bank_again_does_not_rebuild_the_queue(sqlite_db, builds):
    account = {"account": "Mono", "currency": "UAH", "cursor": 5, "recent": 5}
    async with client(console_app()) as c:
        for moment in (5, 9):
            await st.put("finance_mono", "self", {"last": moment, "due": moment, "since": 0, "accounts": {"k": {**account, "recent": moment}}})
            await counts(c)
        assert len(builds) == 1
        await st.put("finance_mono", "self", {"last": 9, "since": 0, "accounts": {"k": {**account, "account": "Mono black"}}})
        await counts(c)
        assert len(builds) == 2


async def test_only_a_changed_letter_is_read_again_and_not_in_the_event_loop(sqlite_db, monkeypatch):
    monkeypatch.setattr(review_queue, "MAX_AGE_S", 0)
    read, original = [], letter_extract.extract

    def spy(row, *args):
        read.append((row["content"], threading.current_thread() is threading.main_thread()))
        return original(row, *args)

    monkeypatch.setattr(letter_extract, "extract", spy)
    monkeypatch.setattr(letter_cache, "_known", type(letter_cache._known)())
    await letters("Transaction 11 USD", "Transaction 12 USD")
    async with client(console_app()) as c:
        assert (await counts(c))["review"] == 2 and len(read) == 2
        await letters("Transaction 13 USD", start=2)
        assert (await counts(c))["review"] == 3 and len(read) == 3
        async with get_session() as db:
            await db.execute(update(EventRow).where(EventRow.source_event_id == "q0").values(content_text="Transaction 140 USD"))
        assert {r["amount"] for r in await opened(c)} == {"12", "13", "140"}
        assert [text for text, _ in read[3:]] == ["Transaction 140 USD"]
        assert not any(in_loop for _, in_loop in read)
        monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","another"]]')  # разрешение снято: разбор не из памяти
        assert not await opened(c)


async def test_answer_in_the_feed_takes_the_row_off_the_queue(sqlite_db, monkeypatch):
    monkeypatch.setattr(review_queue.bybit, "account_scope", lambda: "a" * 64)
    day = ledger.today().isoformat()
    ids = {letter: f"bybit-{day[:4]}{day[5:7]}{letter * 26}" for letter in "cd"}
    await st.put(bybit_sync.STORE, f"{'a' * 64}/{day[:7]}", {"at": st.clock(), "items": {
        key: {"id": key, "source": "Bybit Card", "day": day, "currency": "USD", "amount": amount, "kind": "expense",
              "title": "Покупка", "payer": "unknown", "account_owner": "unknown", "classification": "receipt",
              "merchant": {"name": "", "category": "", "id": "", "scope": "", "mixed": False}, "proof": letter * 64,
              "reason": "Сверьте", "preview": "Bybit", "evidence": [key], "monthly_hint": False}
        for (letter, key), amount in zip(ids.items(), ("11", "12"), strict=True)}})
    await ddl(sqlite_db, (ACCOUNTS, FEED, EDITS))
    await sql(sqlite_db, "INSERT INTO fin_accounts VALUES (1, 'Bybit', :r)", {"r": "bybit:" + "a" * 64})
    await sql(sqlite_db, "INSERT INTO fin_transactions (id, account_id, external_hash) VALUES (1, 1, :h)",
              {"h": bybit_sync.HASH + "c" * 64})
    await journal("plain", account="")  # чьи деньги, известно: второй раз не спрашивают
    async with client(console_app()) as c:
        assert (await counts(c))["review"] == len(await opened(c)) == 2
        await sql(sqlite_db, "INSERT INTO fin_explanations VALUES (1, 1, 'Обед', NULL)")
        assert (await counts(c))["review"] == 1
        assert [r["id"] for r in (await c.get(URL + "/queue")).json()["items"]] == [ids["d"]]  # и в отказах её нет


async def test_an_old_build_does_not_live_forever(sqlite_db, builds, monkeypatch):
    monkeypatch.setattr(review_queue, "MAX_AGE_S", 0)
    async with client(console_app()) as c:
        await counts(c)
        await counts(c)
        assert len(builds) == 2


async def test_access_and_month_are_checked(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as c:
        for path in ("/queue", "/queue/counts"):
            assert (await c.get(URL + path)).status_code == 401
    async with client(app) as c:
        assert (await c.get(URL + "/queue?month=2026-13")).status_code == 422


async def test_questions_and_proposals_are_counted_apart(sqlite_db, monkeypatch):
    async def refs():
        return REFS

    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    async with client(console_app()) as c:
        off = await counts(c)
        assert (off["questions"], off["proposals"]) == (0, 0)  # лента выключена, пунктов в меню нет
        monkeypatch.setenv("FINANCE_FEED", "on")
        await create_tables()
        await suggestions.suggest("question", "a", {"question": "Что это?", "tx_ids": [2, 3]})
        await suggestions.suggest("question", "b", {"question": "Уже объяснено", "tx_ids": [1]})
        await suggestions.suggest("event_link", "4:77", {"excerpt": "Письмо"}, tx_id=4, target_id=77)
        await suggestions.suggest("explanation", "e", {"explanation": "Еда"}, tx_id=8)
        found = await counts(c)
        kinds = [i["kind"] for i in (await c.get(URL + "/financier/questions")).json()["items"]]
        assert (found["questions"], found["proposals"]) == (kinds.count("question"), len(kinds) - kinds.count("question")) == (1, 2)
        await sql(sqlite_db, "DROP TABLE financier_suggestions")
        lost = await counts(c)  # журнала нет: числа вопросов неизвестны, остальное меню на месте
        assert (lost["questions"], lost["proposals"], lost["review"]) == (None, None, found["review"])


async def test_a_page_and_a_whole_month_agree(sqlite_db):
    await letters(*[f"Transaction {n + 1} USD" for n in range(205)])
    pages, before = [], ""
    while before is not None:
        page = await budget_agent.collect("", before)
        pages += page["items"]
        before = page["next"]
    whole = await budget_agent.BudgetAgent.review("", size=None)
    assert whole["next"] is None and {i["id"] for i in whole["items"]} == {i["id"] for i in pages} and len(pages) == 205


async def tab(view, name):
    return view.get_by_role("navigation", name="Разделы финансов").get_by_role("button", name=name, exact=True)


async def rows_on_screen(view):
    more = view.get_by_role("button", name="Показать ещё", exact=True)
    while await more.count():
        await more.click()
    return await view.locator(".fin-ledger .fin-entry").count()


@pytest.mark.parametrize("dark", [False, True])
@pytest.mark.parametrize("width", [375, 1280])
async def test_menu_numbers_match_the_opened_lists(served, chromium, sqlite_db, monkeypatch, width, dark):
    async def refs():
        return REFS

    monkeypatch.setattr(scope, "confirmed_refs", refs)
    monkeypatch.setenv("FINANCE_FEED", "on")
    await seed(sqlite_db, ROWS)
    await create_tables()
    await suggestions.suggest("question", "a", {"question": "Что это за операции?", "tx_ids": [2, 3]})
    await suggestions.suggest("event_link", "4:77", {"excerpt": "Письмо о доходе"}, tx_id=4, target_id=77)
    await suggestions.suggest("event_link", "8:78", {"excerpt": "Письмо о покупке"}, tx_id=8, target_id=78)
    await letters(*[f"Transaction {n + 1} USD" for n in range(60)], "Payment declined 7 USD")
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        review, asked, offered = [await tab(view, n) for n in ("На разбор", "Вопросы", "Предложения")]
        await review.locator(".counter").get_by_text("60", exact=True).wait_for()
        await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
        assert await asked.locator(".counter").inner_text() == "1" and await offered.locator(".counter").inner_text() == "2"
        assert await review.get_attribute("aria-description") == "Ждут решения: 60"
        shade = "dark" if dark else "light"
        await browser.shot(page, f"menu-{width}-{shade}")
        await review.click()
        await view.locator(".fin-ledger .fin-entry").first.wait_for()
        assert await rows_on_screen(view) == 60
        await view.evaluate("e => e.closest('.body, .content')?.scrollTo(0, 0)")
        await browser.shot(page, f"review-{width}-{shade}")
        assert await browser.no_sideways_scroll(page)
        assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")

        await letters("Transaction 61 USD", start=100)  # новое письмо приходит само, без обновления экрана
        await review.locator(".counter").get_by_text("61", exact=True).wait_for(timeout=20000)
        await view.locator(".fin-entry").filter(has_text="61 USD").wait_for()
        await view.locator(".fin-entry").filter(has_text="61 USD").get_by_role("button", name="Подтвердить или исправить").click()
        await view.get_by_role("button", name="Не учитывать", exact=True).click()
        await review.locator(".counter").get_by_text("60", exact=True).wait_for()
        await view.locator(".fin-ledger .fin-entry").first.wait_for()
        assert await rows_on_screen(view) == 60

        await offered.click()
        await view.locator(".fin-question").first.wait_for()
        assert await view.locator(".fin-question").count() == 2
        await browser.shot(page, f"proposals-{width}-{shade}")
        await asked.click()
        await view.locator("[data-kind=question]").wait_for()
        assert await view.locator(".fin-question").count() == 1
        await browser.shot(page, f"questions-{width}-{shade}")
        await view.get_by_role("button", name="Не отвечать", exact=True).click()
        await view.get_by_role("button", name="Закрыть без ответа", exact=True).click()
        await view.get_by_text("Открытых вопросов нет.", exact=True).wait_for()
        await asked.locator(".counter").wait_for(state="detached")  # ноль не показывается
        assert not errors
    finally:
        await page.context.close()


async def failing_counts(page, asked, *, broken=True):
    async def answer(route):
        asked.append(route.request.url.split("/finance")[-1].split("?")[0])
        if broken and asked[-1] == "/queue/counts":
            await route.fulfill(status=500, json={"detail": "fixture"})
        else:
            await route.continue_()

    await page.route("**/finance/queue**", answer)


async def feed_on(monkeypatch, sqlite_db):
    async def refs():
        return REFS

    monkeypatch.setattr(scope, "confirmed_refs", refs)
    monkeypatch.setenv("FINANCE_FEED", "on")
    await seed(sqlite_db, ROWS)
    await create_tables()


async def test_failed_numbers_do_not_start_a_circle_of_requests(served, chromium, sqlite_db, monkeypatch):
    await feed_on(monkeypatch, sqlite_db)
    await letters("Transaction 1 USD")
    page, _ = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        review = await tab(view, "На разбор")
        await review.locator(".counter").get_by_text("1", exact=True).wait_for()
        await review.click()
        await view.locator(".fin-ledger .fin-entry").first.wait_for()
        asked = []
        await failing_counts(page, asked)
        await letters("Transaction 2 USD", start=50)
        await browser.window(page, "finance").get_by_role("button", name="Обновить раздел", exact=True).click()
        await view.locator(".fin-entry").filter(has_text="2 USD").wait_for()  # список открылся и без чисел
        await page.wait_for_timeout(3000)
        assert asked.count("/queue/counts") <= 4 and asked.count("/queue") <= 3, asked
        assert await review.locator(".counter").inner_text() == "1"  # прежнее число до первого удачного ответа
        await page.unroute("**/finance/queue**")
        asked.clear()
        await failing_counts(page, asked, broken=False)
        await browser.window(page, "finance").get_by_role("button", name="Обновить раздел", exact=True).click()
        await review.locator(".counter").get_by_text("2", exact=True).wait_for()
        await page.wait_for_timeout(1500)
        assert asked.count("/queue/counts") <= 4 and asked.count("/queue") <= 3, asked
    finally:
        await page.context.close()


async def test_opening_reads_the_numbers_once_and_no_broker_costs(served, chromium, sqlite_db):
    page, errors = await browser.open_console(chromium, served, 1280, "")
    try:
        asked = []

        async def answer(route):
            asked.append(route.request.url.split("/finance")[-1].split("?")[0])
            if asked[-1] == "/broker":
                await route.fulfill(json={"available": False, "reason": "Нет расходов"})
            else:
                await route.continue_()

        await page.route("**/finance/**", answer)
        async with page.expect_response("**/finance/suggestions**"):
            await page.evaluate("location.hash = '#finance'")
        await page.wait_for_timeout(1000)
        assert asked.count("/queue/counts") == asked.count("/overview") == 1 and "/broker" not in asked, asked
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        await view.get_by_text("Нет расходов").wait_for()
        assert asked.count("/broker") == 1 and not errors
    finally:
        await page.context.close()


async def test_unknown_numbers_leave_the_menu_items(served, chromium, sqlite_db, monkeypatch):
    await feed_on(monkeypatch, sqlite_db)
    page, _ = await browser.open_console(chromium, served, 375, "")
    try:
        asked = []
        await failing_counts(page, asked)
        await page.evaluate("location.hash = '#finance'")
        view = browser.window(page, "finance").locator(".fin-page")
        for name in ("На разбор", "Вопросы", "Предложения"):
            await (await tab(view, name)).wait_for()
        await page.wait_for_timeout(1000)
        assert "/queue/counts" in asked and not await view.locator(".fin-tabs .counter").count()
        assert await (await tab(view, "Вопросы")).count() == await (await tab(view, "Предложения")).count() == 1
    finally:
        await page.context.close()
