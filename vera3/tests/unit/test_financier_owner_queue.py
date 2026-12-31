"""Одна очередь вопросов владельцу: один текущий вопрос, ответ запоминается и закрывает такие же. Данные выдуманы."""
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard.console.finance import scope
from dashboard.console.financier import backlog_reads, journal, owner_queue, suggestions
from dashboard.console.financier.question_text import Operation, question
from financier_support import create_tables, sql
from test_finance_auto_rules import M139
from test_finance_feed import REFS, seed
from test_financier_owner_rules import F5
from vera_shared.finance import explain_owner_rules
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
URL = "/console/api/finance"
SHOPS = ("Shop One", "Shop Two", "Кафе Зразок", "Аптека Зразок", "Book Store", "Таксі Зразок", "Garden Shop")
# Десять спорных операций: три у одного магазина, остальные у разных, новые сверху.
TEN = [(n, 1, "card", n, f"-{10 * n}", "Shop One" if n in (1, 4, 9) else SHOPS[n % 7 or 6] + f" {n}", "unknown")
       for n in range(1, 11)]


async def reviewed(db, *ids):
    """Финансист закончил разбор этих операций и ничего не нашёл."""
    for ident in ids:
        await sql(db, "INSERT INTO financier_seen (subject, fingerprint, attempts, outcome, updated_at)"
                      " VALUES (:s, 'd:x', 0, 'done', :at)", {"s": f"tx:{ident}", "at": utc_naive_now()})


async def seed_queue(db, rows, monkeypatch):
    """Лента, журнал Финансиста и правила владельца, как после миграций 106–139. Все операции уже разобраны."""
    async def refs():
        return REFS

    monkeypatch.setattr(scope, "confirmed_refs", refs)
    monkeypatch.setenv("FINANCE_FEED", "on")
    await seed(db, rows)
    for statement in (*F5, *M139[:2]):
        await sql(db, statement)
    await create_tables()
    await reviewed(db, *(row[0] for row in rows))


@pytest_asyncio.fixture
async def ten(sqlite_db, monkeypatch):
    await seed_queue(sqlite_db, TEN, monkeypatch)
    return sqlite_db


async def _question(c):
    found = (await c.get(URL + "/financier/question")).json()
    assert found["available"]
    return found


async def _answer(c, question, words, **more):
    for tx in question["operations"]:
        assert (await c.post(f"{URL}/feed/{tx['id']}/classify", json={"explanation": words, **more})).status_code == 200


async def test_ten_disputed_operations_are_asked_one_question_at_a_time(ten):
    async with client(console_app()) as c:
        first = await _question(c)
        asked = first["question"]
        # три покупки у одного магазина — один вопрос, поэтому вопросов восемь, а на экране один
        assert first["left"] == 7 and [tx["id"] for tx in asked["operations"]] == [1, 4, 9]
        assert "Shop One: 3 платежа" in asked["text"] and asked["text"].endswith("На что это?")
        assert "tx_id" not in asked["text"] and asked["remember"] and asked["guess"] is None
        await _answer(c, asked, "Продукты")
        following = await _question(c)
        assert following["left"] == 6 and [tx["id"] for tx in following["question"]["operations"]] == [2]
        seen = [following["question"]["id"]]
        while (now := await _question(c))["question"]:
            await _answer(c, now["question"], "Разное")
            seen.append(now["question"]["id"])
        assert len(set(seen)) == 7 and now == {"available": True, "question": None, "left": 0}


async def test_an_answer_about_one_operation_closes_the_same_past_and_future_ones(ten):
    async with client(console_app()) as c:
        asked = (await _question(c))["question"]
        # ответ только об одной из трёх одинаковых операций и без отметок: он запоминается сам
        assert (await c.post(f"{URL}/feed/1/classify", json={"explanation": "Продукты"})).json()["rule"] is True
        left = await _question(c)
        assert left["left"] == 6 and left["question"]["id"] != asked["id"]
        await sql(ten, "INSERT INTO fin_transactions (id, account_id, op_type, at, day, amount, currency, counterparty_raw,"
                       " status) VALUES (11, 3, 'card', :at, date(:at), -5, 'UAH', ' shop  ONE', 'unknown')",
                  {"at": utc_naive_now()})  # новая такая же покупка, на другом своём счёте
        await reviewed(ten, 11)
        again = await _question(c)
        assert again["left"] == 6 and again["question"]["id"] == left["question"]["id"]
        named = {tx["id"] for item in await owner_queue._items(REFS) for tx in item["operations"]}
        assert not named & {1, 4, 9, 11}


async def test_rule_undo_returns_the_operations_to_the_queue(ten):
    async with client(console_app()) as c:
        await c.post(f"{URL}/feed/1/classify", json={"explanation": "Продукты"})
        rule, = await explain_owner_rules.rules()
        assert (await c.post(f"{URL}/financier/rules/{rule.id}/revoke", json={})).status_code == 200
        asked = next(item for item in await owner_queue._items(REFS) if "Shop One:" in item["text"])
        assert [tx["id"] for tx in asked["operations"]] == [4, 9]  # сам ответ об операции 1 остался
        # ответ «только об этой» правилом не становится
        assert (await c.post(f"{URL}/feed/4/classify", json={"explanation": "Подарок", "future": False})).json()["rule"] is False
        assert await explain_owner_rules.rules() == []
        assert any([tx["id"] for tx in item["operations"]] == [9] for item in await owner_queue._items(REFS))


async def test_a_guess_is_asked_as_yes_or_no_and_can_be_declined_or_skipped(sqlite_db, monkeypatch):
    rows = [(1, 1, "statement", 1, "-120", None, "unknown"), (2, 1, "statement", 2, "-70", None, "unknown"),
            (5, 2, "statement", 3, "-9", "Чужое", "unknown")]
    await seed_queue(sqlite_db, rows, monkeypatch)
    await sql(sqlite_db, "UPDATE fin_transactions SET description = 'Списання відсотків' WHERE id = 1")
    await suggestions.suggest("explanation", "bank:interest:x", {"explanation": "Проценты, начисленные банком",
                                                                 "note": "Период в тексте банка не указан",
                                                                 "similar": {"tx_ids": [1]}})
    await suggestions.suggest("explanation", "foreign", {"explanation": "SENTINEL", "tx_ids": [2, 5]})
    async with client(console_app()) as c:
        found = await _question(c)
        asked = found["question"]
        assert found["left"] == 1 and asked["guess"] == "Проценты, начисленные банком" and asked["note"]
        assert asked["text"].endswith("Банк пишет: «Списання відсотків». Похоже, это «Проценты, начисленные банком». Верно?")
        assert not asked["remember"]  # получатель не назван: правила из ответа не бывает
        assert (await c.post(f"{URL}/financier/suggestions/{asked['offer']['id']}/reject", json={"seen": "x"})).status_code == 409
        declined = await c.post(f"{URL}/financier/suggestions/{asked['offer']['id']}/reject", json={"seen": asked["offer"]["seen"]})
        assert declined.status_code == 200
        plain = (await _question(c))["question"]
        assert plain["guess"] is None and plain["text"].endswith("Банк пишет: «Списання відсотків». На что это?")
        # догадка, где названа чужая операция, владельцу не показана, и о чужой операции решить нельзя
        other = next(item for item in await owner_queue._items(REFS) if item["id"] == "tx:2")
        assert other["guess"] is None and "SENTINEL" not in str(await owner_queue._items(REFS))
        foreign = next(row for row in await suggestions.open_list() if row["key"] == "foreign")
        refused = await c.post(f"{URL}/financier/suggestions/{foreign['id']}/reject",
                               json={"seen": suggestions.content_mark(foreign)})
        assert refused.status_code == 409 and "SENTINEL" not in refused.text
        assert (await c.post(f"{URL}/financier/suggestions/999/reject", json={"seen": "x"})).status_code == 404
        assert (await c.post(f"{URL}/financier/question/skip", json={"tx_ids": [1, 5]})).status_code == 409
        assert (await c.post(f"{URL}/financier/question/skip", json={"tx_ids": [1]})).status_code == 200
        assert (await _question(c))["question"]["id"] == "tx:2" and await journal.refused_in([1, 2]) == {1}


async def test_operations_still_under_review_or_explained_are_not_asked(sqlite_db, monkeypatch):
    rows = [(1, 1, "card", 1, "-10", "Shop One", "unknown"), (2, 1, "card", 2, "-20", "Shop Two", "explained"),
            (3, 1, "card", 3, "-30", "Shop Three", None)]
    await seed_queue(sqlite_db, rows, monkeypatch)
    await sql(sqlite_db, "DELETE FROM financier_seen WHERE subject = 'tx:3'")  # разбор ещё идёт
    await suggestions.suggest("question", "1", {"question": "Слова модели"}, tx_id=1)  # прежняя строка вопроса
    assert [item["id"] for item in await owner_queue._items(REFS)] == ["tx:1"]
    assert "Слова модели" not in str(await owner_queue._items(REFS))
    await sql(sqlite_db, "DROP TABLE financier_seen")
    assert await owner_queue.current() == {"available": False, "question": None, "left": 0}  # это не «вопросов нет»


async def test_rules_are_tried_only_on_operations_nothing_else_explains(sqlite_db, monkeypatch):
    """Счётчик меню спрашивает очередь постоянно: объяснённые операции правилами не перебираются."""
    rows = [(1, 1, "card", 1, "-10", "Shop One", "unknown"), (2, 1, "card", 2, "-20", None, "explained"),
            (3, 1, "card", 3, "-30", "Shop Three", "explained")]
    await seed_queue(sqlite_db, rows, monkeypatch)
    await sql(sqlite_db, "UPDATE fin_transactions SET explained_by = 'owner' WHERE id IN (2, 3)")
    tried, whole = [], backlog_reads.ruled_ids

    async def ruled(refs, only=None):
        tried.append(sorted(only))
        return await whole(refs, only)

    monkeypatch.setattr(backlog_reads, "ruled_ids", ruled)
    assert [item["id"] for item in await owner_queue._items(REFS)] == ["tx:1"]
    assert await backlog_reads.unexplained(REFS) == {1}
    assert tried == [[1], [1]]


TODAY = date(2026, 12, 20)


def _op(who, amount, day, description=None, currency="VND"):
    return Operation(who, description, Decimal(amount), currency, date(2026, 12, day))


@pytest.mark.parametrize(("operations", "guess", "text"), [
    ([_op("Coffee House", "-185000", 3)], None, "3 декабря ушло 185 000 VND, получатель Coffee House. На что это?"),
    ([_op("Coffee House", "-185000", day) for day in (1, 9, 20)], None,
     "Coffee House: 3 платежа с 1 по 20 декабря, всего 555 000 VND. На что это?"),
    ([_op(None, "-420000", 5, "Оплата QR")], None, "5 декабря ушло 420 000 VND. Банк пишет: «Оплата QR». На что это?"),
    ([_op("4441 11** **** 1234", "-900", 7, currency="UAH")], None,
     "7 декабря ушло 900 UAH. Банк пишет: «4441 11** **** 1234». На что это?"),
    ([_op(None, "-12.5", 8, currency="USD")], None, "8 декабря ушло 12,50 USD, получатель не указан. На что это?"),
    ([_op("Ivan Zrazok", "5000000", 10)], None, "10 декабря пришло 5 000 000 VND от Ivan Zrazok. За что это?"),
    ([_op(None, "700", 11, "Зарахування", "UAH")], None,
     "11 декабря пришло 700 UAH. Банк пишет: «Зарахування». От кого и за что?"),
    ([_op(None, "-120", 12, "Списання відсотків", "UAH")], "Проценты, начисленные банком.",
     "12 декабря ушло 120 UAH. Банк пишет: «Списання відсотків». Похоже, это «Проценты, начисленные банком». Верно?"),
    ([_op(None, "-1000", 13, currency="USD"), _op(None, "1000", 13, currency="USD")], "Перевод между своими счетами",
     "13 декабря 1 000 USD ушло с одного вашего счёта и пришло на другой. Похоже, это «Перевод между своими счетами». Верно?"),
])
async def test_question_says_what_how_much_and_when_in_plain_words(operations, guess, text):
    said = question(operations, guess, today=TODAY)
    assert said == text
    assert said.count(".") + said.count("?") <= 4 and "tx" not in said and "id" not in said.casefold().split()


async def test_an_older_operation_is_named_with_its_year():
    assert question([Operation("Coffee House", None, Decimal("-5"), "USD", date(2025, 3, 2))], today=TODAY).startswith(
        "2 марта 2025 ушло 5 USD")
