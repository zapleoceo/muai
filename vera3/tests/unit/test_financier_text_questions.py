"""Операции без контрагента: предложение по фразе банка или один вопрос на группу, без модели. Данные выдуманы."""
from dataclasses import replace
from datetime import timedelta

import pytest
from dashboard.console.department import roles
from dashboard.console.financier import (
    backlog,
    backlog_queue,
    bank_rule,
    engine_role,
    journal,
    passes,
    suggestions,
    text_questions,
    text_scan,
    transfer_scan,
)
from dashboard.console.financier.tables import REVISION, suggestions_table
from dashboard.console.financier.text_groups import grouped
from financier_support import NOW, sql
from sqlalchemy import select
from test_financier_backlog import CTX as ONE_ACCOUNT
from test_financier_backlog import (  # noqa: F401 — фикстуры
    DONE,
    _add,
    _answer,
    _model,
    clock,
    queue,
)

pytestmark = pytest.mark.asyncio
CTX = replace(ONE_ACCOUNT, refs={"mono:k1", "mono:k2"})
CARD = "Покупка по карте · Bybit"
FRESH = "2026-12-19 09:00:00"


async def _text(db, ident, text=CARD, amount="-3", account=1, currency="USD", at="2026-01-05 09:00:00"):
    await _add(db, ident, name=None, amount=amount, at=at)
    await sql(db, "UPDATE fin_transactions SET description=:d, account_id=:a, currency=:c WHERE id=:i",
              {"d": text, "a": account, "c": currency, "i": ident})


async def _open(kind=None):
    found = sorted(await suggestions.open_list(), key=lambda row: row["id"])
    return [row for row in found if kind in (None, row["kind"])]


def _ids(row):
    return row["payload"].get("tx_ids") or row["payload"]["similar"]["tx_ids"]


async def _pass(ask=None):
    return await backlog.backlog_pass(CTX, ask)


async def test_the_bank_names_charges_and_a_jar(queue):  # noqa: F811
    for ident in range(1, 6):
        await _text(queue, ident, "За перевищення кредитного ліміту", amount=f"-{ident}")
    for ident in (6, 7):
        await _text(queue, ident, "Списання MONO_percent")
    for ident in (8, 9, 10):
        await _text(queue, ident, "Часткове зняття банки «Зразок»", amount=f"{ident}")
    ask, calls = _model(DONE)
    state = await _pass(ask)
    assert state["result"] == {"bank_rule": 10} and (state["unknown"], state["asked"]) == (10, 10) and not calls
    found = await _open()
    assert {row["payload"]["rule"]: _ids(row) for row in found} == {
        "over_limit": [1, 2, 3, 4, 5], "interest": [6, 7], "jar": [8, 9, 10]}
    assert {row["kind"] for row in found} == {"explanation"}
    assert (await _pass(ask))["result"] == {} and await _open() == found and not calls
    assert await suggestions.reject(next(row["id"] for row in found if row["payload"]["rule"] == "jar"))
    await _pass(ask)
    asked, = await _open("question")  # отклонённое предложение не вернулось, осталось спросить один раз
    assert _ids(asked) == [8, 9, 10] and len(await _open()) == 3 and not calls


async def test_a_cancellation_names_its_only_purchase(queue):  # noqa: F811
    await _text(queue, 1, "Кава Зразок", amount="-7")
    await _text(queue, 2, "Скасування. Кава Зразок", amount="7", at="2026-01-06 09:00:00")
    await _pass()
    offer, = await _open("explanation")
    assert (offer["key"], _ids(offer)) == ("bank:cancelled:2", [2])
    assert offer["payload"]["evidence"] == {"purchase_tx_id": 1, "purchase_day": "2026-01-05"}
    before = await _open()
    await _pass()
    assert await _open() == before


@pytest.mark.parametrize("other", [
    {"ident": 3, "text": "Кава Зразок", "amount": "-7"},  # две покупки
    {"ident": 3, "text": "Скасування. Кава Зразок", "amount": "7", "at": "2026-01-07 09:00:00"},  # две отмены
    {"ident": 1, "text": "Кава Зразок", "amount": "-7", "account": 2}, {"ident": 1, "text": "Кава Зразок", "amount": "-8"},
    {"ident": 1, "text": "Кава Зразок", "amount": "-7", "currency": "UAH"}, {"ident": 1, "text": "Чай", "amount": "-7"},
    {"ident": 1, "text": "Кава Зразок", "amount": "-7", "at": "2026-01-08 09:00:00"},
    {"ident": 1, "text": "Кава Зразок", "amount": "-7", "at": "2025-10-01 09:00:00"}])
async def test_a_cancellation_without_one_purchase_says_only_that(queue, other):  # noqa: F811
    if other["ident"] != 1:
        await _text(queue, 1, "Кава Зразок", amount="-7")
    await _text(queue, 2, "Скасування. Кава Зразок", amount="7", at="2026-01-06 09:00:00")
    await _text(queue, **other)
    await _pass()
    offer = next(row for row in await _open("explanation") if row["key"] == "bank:cancelled:2")
    assert "evidence" not in offer["payload"] and "не определена" in offer["payload"]["note"]


async def test_purchases_without_a_merchant_take_two_questions(queue):  # noqa: F811
    for ident in range(1, 13):
        await _text(queue, ident, at=f"2026-01-{ident:02} 09:00:00")
    for ident in range(13, 17):
        await _text(queue, ident, amount=f"-{ident}")
    ask, calls = _model(DONE)
    state = await _pass(ask)
    assert state["result"] == {"no_data": 16} and (state["unknown"], state["asked"]) == (16, 16) and not calls
    same, mixed = found = await _open()
    assert _ids(same) == list(range(1, 13)) and "3 USD" in same["payload"]["question"]
    assert _ids(mixed) == [13, 14, 15, 16] and "similar" not in mixed["payload"]  # у каждой суммы свой ответ
    assert (await _pass(ask))["result"] == {} and await _open() == found
    await _text(queue, 17, f"{CARD} · ожидает")
    await _text(queue, 18, amount="-13")
    await _pass(ask)
    assert [_ids(row) for row in await _open()] == [[*range(1, 13), 17], [13, 18], [14, 15, 16]] and not calls
    assert await sql(queue, "SELECT count(*) FROM fin_explanations") == [(0,)]
    assert await sql(queue, "SELECT count(*) FROM fin_explain_rules") == [(0,)]


@pytest.mark.parametrize("change", [{"amount": "-4"}, {"account": 2}, {"currency": "UAH"}, {"amount": "3"}])
async def test_another_amount_account_or_currency_stays_apart(queue, change):  # noqa: F811
    for ident in (1, 2):
        await _text(queue, ident)
    for ident in (3, 4):
        await _text(queue, ident, **change)
    await _pass()
    assert [_ids(row) for row in await _open()] == [[1, 2], [3, 4]]


@pytest.mark.parametrize("change,groups", [
    ({"amount": "-4"}, [[1, 2]]), ({"account": 2}, [[1], [2]]), ({"currency": "UAH"}, [[1], [2]]),
    ({"amount": "4"}, [[1], [2]]), ({"text": "Інший З."}, [[1], [2]])])
async def test_a_payee_in_the_text_is_one_question(queue, change, groups):  # noqa: F811
    await _text(queue, 1, "Зразок І.")
    await _text(queue, 2, **{"text": "зразок  І.", **change})
    ask, calls = _model(DONE)
    await _pass(ask)
    found = await _open()
    assert [_ids(row) for row in found] == groups and "«Зразок І.»" in found[0]["payload"]["question"] and not calls


@pytest.mark.parametrize("text", [CARD, "Возврат по карте · Bybit", "Перевод", "Переказ на картку", "deposit TRX",
                                  "Оплата QR", "Перевод через приложение", "Card purchase", "POS payment", "Thanh toán QR",
                                  "Chuyển khoản ngân hàng", "На карту **** 1234", "Зразок І."])
async def test_an_answer_about_one_purchase_without_a_merchant_stays_with_it(queue, clock, text):  # noqa: F811
    for ident in (1, 2, 3):
        await _text(queue, ident, text)
    await _pass()
    asked, = await _open()
    assert _ids(asked) == [1, 2, 3] and "similar" not in asked["payload"]
    await _answer(queue, 1, "Проезд", NOW + timedelta(hours=1))
    clock.now = NOW + timedelta(hours=2)
    for _ in range(2):
        await _pass()
        asked, = await _open()  # тот же текст бывает у другого продавца: ответ остальным не предлагается
        assert asked["kind"] == "question" and _ids(asked) == [2, 3] and "similar" not in asked["payload"]
    await _text(queue, 4, text)
    await _pass()
    assert [_ids(row) for row in await _open()] == [[2, 3, 4]]
    assert await sql(queue, "SELECT count(*) FROM fin_explain_rules") == [(0,)]


async def test_an_answer_about_one_of_different_amounts_is_not_shared(queue, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _text(queue, ident, amount=f"-{ident}")
    await _pass()
    await _answer(queue, 1, "Проезд", NOW + timedelta(hours=1))
    clock.now = NOW + timedelta(hours=2)
    await _pass()
    asked, = await _open()
    assert asked["kind"] == "question" and _ids(asked) == [2, 3]


async def test_a_refusal_closes_only_the_operations_it_names(queue):  # noqa: F811
    for ident, amount in ((1, "-3"), (2, "-3"), (3, "-5")):
        await _text(queue, ident, amount=amount)
    await _pass()
    for row in await _open():
        assert await suggestions.reject(row["id"])
    kept = await sql(queue, "SELECT * FROM financier_suggestions ORDER BY id")
    state = await _pass()
    assert not await _open() and (state["unknown"], state["asked"]) == (3, 0)
    await _text(queue, 4)  # та же сумма, но операция новая: о ней ещё не спрашивали
    await _text(queue, 5, amount="-9")
    for _ in range(2):
        await _pass()
        found = await _open()
        assert [_ids(row) for row in found] == [[4], [5]] and all(row["key"].endswith("#2") for row in found)
    assert (await sql(queue, "SELECT * FROM financier_suggestions ORDER BY id"))[:2] == kept


async def test_a_refused_payee_is_asked_about_new_operations(queue):  # noqa: F811
    await _text(queue, 1, "Зразок І.")
    await _pass()
    asked, = await _open()
    assert await suggestions.reject(asked["id"])
    await _text(queue, 2, "Зразок І.")
    await _pass()
    assert [_ids(row) for row in await _open()] == [[2]]


async def test_a_changed_operation_is_asked_about_again(queue, clock):  # noqa: F811
    for ident in (1, 2):
        await _text(queue, ident)
    await _pass()
    asked, = await _open()
    assert await suggestions.reject(asked["id"])
    clock.now = NOW + timedelta(hours=2)
    await sql(queue, "UPDATE fin_transactions SET amount = -8, updated_at = :at WHERE id = 1", {"at": NOW + timedelta(hours=1)})
    await _pass()
    assert [_ids(row) for row in await _open()] == [[1]]  # прежний отказ был о другой сумме, операция 2 не менялась


async def test_what_was_shown_stays_in_the_history(queue, clock):  # noqa: F811
    for ident in (1, 2):
        await _text(queue, ident)
    await _pass()
    first, = await _open()
    await _answer(queue, 1, "Проезд", NOW + timedelta(hours=1))
    clock.now = NOW + timedelta(hours=2)
    await _pass()
    await _text(queue, 3)
    await _pass()
    last, = await _open()
    assert (_ids(first), _ids(last), last["key"]) == ([1, 2], [2, 3], f"{first['key']}#3")
    rows = await journal.naming([1, 2, 3])
    assert [row["id"] for row in rows] == [last["id"]]  # закрытая кодом ревизия решением владельца не считается
    async with queue() as s:
        old, middle, _ = (await s.execute(select(suggestions_table).order_by(suggestions_table.c.id))).mappings().all()
    closed = old["payload"]["closed"]
    assert {k: v for k, v in old["payload"].items() if k != "closed"} == first["payload"] and _ids(middle) == [2]
    assert (old["status"], old["decided_by"], closed["reason"]) == ("rejected", REVISION, "revision")
    assert closed["next"] == middle["key"] and old["decided_at"] == clock.now
    assert not await suggestions.reject(old["id"])  # ответ на прежний вопрос к новым операциям не относится
    for ident in (2, 3):
        await _answer(queue, ident, "Проезд", clock.now + timedelta(hours=1))
    clock.now += timedelta(hours=2)
    await _pass()
    assert not await _open() and len(await sql(queue, "SELECT id FROM financier_suggestions")) == 3


async def test_a_widened_question_keeps_the_first_operation(queue, clock):  # noqa: F811
    await _text(queue, 1)
    await _pass()
    first, = await _open()
    await _text(queue, 2)
    await _pass()
    wide, = await _open()
    assert _ids(first) == [1] and _ids(wide) == [1, 2]
    for _ in range(4):  # первую ревизию закрыл код: отказом владельца она не становится
        await _pass()
        assert await _open() == [wide]
    await _answer(queue, 1, "Проезд", NOW + timedelta(hours=1))
    clock.now = NOW + timedelta(hours=2)
    for _ in range(3):
        await _pass()
        left, = await _open()
        assert _ids(left) == [2]
    assert await sql(queue, "SELECT id, explanation FROM fin_transactions ORDER BY id") == [(1, "Проезд"), (2, None)]


async def test_every_reader_tells_a_closed_revision_from_a_refusal(queue):  # noqa: F811
    async def readers():
        return (await suggestions.rejections(["bank:tax:USD"]), await bank_rule.refused_keys(),
                bank_rule.refused(await bank_rule.proposals()), await journal.refused_in([1]),
                [row["status"] for row in await journal.naming([1])], await suggestions.count())
    similar = {"similar": {"tx_ids": [1]}}
    await suggestions.suggest("explanation", "bank:tax:USD", similar)
    await suggestions.suggest("question", "text:one", similar)
    for row in await _open():
        assert await suggestions.reject(row["id"], by=REVISION)
    assert await readers() == ({}, set(), set(), set(), [], 0)
    await sql(queue, "UPDATE financier_suggestions SET decided_by = 'owner'")
    said, *others = await readers()
    assert said.keys() == {"bank:tax:USD"} and others == [{"bank:tax:USD"}, {"bank:tax:USD"}, {1}, ["rejected"] * 2, 0]


async def test_a_refused_bank_offer_is_not_a_rule_for_the_group(queue):  # noqa: F811
    await _text(queue, 1, "Списання MONO_percent")
    await _pass()
    offer, = await _open()
    assert offer["kind"] == "explanation" and await suggestions.reject(offer["id"])
    await _pass()
    asked, = await _open()
    assert asked["kind"] == "question" and _ids(asked) == [1] and await suggestions.reject(asked["id"])
    await _text(queue, 2, "Списання MONO_percent")
    for _ in range(3):
        await _pass()
        rest, = await _open()
        assert rest["kind"] == "question" and _ids(rest) == [2]  # новая не потеряна, прежнее предложение не вернулось
    assert await sql(queue, "SELECT count(*) FROM fin_explanations") == [(0,)]
    assert await sql(queue, "SELECT count(*) FROM fin_transactions WHERE status IS NOT NULL") == [(0,)]


async def test_a_long_journal_is_asked_about_in_bounded_parts(queue, monkeypatch):  # noqa: F811
    size, groups, page, members, part = 200, 40, 30, 75, 60  # весь журнал не помещается в пределы одного прохода
    await sql(queue, "INSERT INTO fin_transactions (id, account_id, op_type, at, day, amount, currency, description)"
                     " VALUES (:i, 1, 'statement', '2026-01-05 09:00:00', '2026-01-05', :m, 'USD', :d)",
              [{"i": i, "m": -(1 + i % groups), "d": CARD} for i in range(1, size + 1)])
    await sql(queue, "INSERT INTO financier_seen (subject, fingerprint, attempts, outcome, updated_at)"
                     " VALUES (:s, 'd:old', 0, 'done', :at)", [{"s": f"tx:{i}", "at": NOW} for i in range(1, size + 1)])
    for module, name, value in ((text_scan, "PAGE", page), (text_scan, "MEMBERS", members), (text_questions, "NEW_QUESTIONS", page),
                                (transfer_scan, "PAGE", part)):
        monkeypatch.setattr(module, name, value)
    read, checked = [], []

    def counted(real):
        async def call(*args, **kwargs):
            found = await real(*args, **kwargs)
            read.append(len(found))
            return found
        return call
    for name in ("unnamed", "operations"):
        monkeypatch.setattr(backlog_queue, name, counted(getattr(backlog_queue, name)))
    real = bank_rule.unreviewed

    async def unreviewed(refs, only=None):
        checked.append(only)
        return await real(refs, only)
    monkeypatch.setattr(bank_rule, "unreviewed", unreviewed)

    async def circle():
        for count in range(1, 60):
            read.clear()
            state = await _pass()  # место берётся из базы, как после перезапуска
            assert sum(read) <= members + 3 * page
            if not state["texts"]["cursor"]:
                return count
        raise AssertionError("круг не закончен")
    assert await circle() > 5
    await circle()  # покупки разных сумм, которым не хватило места, находят свою группу на втором круге
    found = await suggestions.open_list(1000)
    assert sorted(ident for row in found for ident in _ids(row)) == list(range(1, size + 1)) and len(found) == groups
    await circle()
    assert await suggestions.open_list(1000) == found  # второй круг ничего не меняет
    assert checked and all(only is not None and len(only) <= 2 * part for only in checked)


async def test_a_question_names_every_operation_it_covers(queue):  # noqa: F811
    for ident in range(1, 26):
        await _text(queue, ident, amount=f"-{ident}")
    await _pass()
    row, = await _open()
    assert len(_ids(row)) == text_questions.SIZE and "и ещё" not in row["payload"]["question"]
    assert all(f": {ident} USD" in row["payload"]["question"] for ident in _ids(row))
    assert ": 21 USD" not in row["payload"]["question"]  # не названа, значит и не входит


@pytest.mark.parametrize("text", [CARD, "Переказ Зразок"])
async def test_a_question_about_one_operation_names_its_day_and_amount(queue, text):  # noqa: F811
    await _text(queue, 1, text, amount="-7", at="2026-01-05 09:00:00")
    await _pass()
    row, = await _open()
    assert "2026-01-05: 7 USD" in row["payload"]["question"]


async def test_an_open_question_with_a_shorter_text_is_replaced_once(queue):  # noqa: F811
    for ident in (1, 2):
        await _text(queue, ident)
    await _pass()
    row, = await _open()
    await sql(queue, "UPDATE financier_suggestions SET payload = json_set(payload, '$.question', 'Старый текст')")
    await _pass()
    fresh, = await _open()
    assert fresh["payload"] == row["payload"] and fresh["key"] == f"{row['key']}#2"
    await _pass()
    assert await _open() == [fresh]


async def test_an_unavailable_ledger_keeps_the_place_of_questions(queue, monkeypatch):  # noqa: F811
    await _text(queue, 1)

    async def away(name):
        return name != "fin_transactions"
    monkeypatch.setattr(text_questions, "has_table", away)
    place = {"cursor": 7, "recheck": 3}
    assert await text_questions.refresh(CTX.refs, "v", NOW, place) == text_questions.Outcome(0, place)


async def test_a_question_about_a_vanished_operation_is_closed(queue):  # noqa: F811
    await _text(queue, 1)
    await _pass()
    await sql(queue, "DELETE FROM fin_transactions")
    await _pass()
    assert not await _open() and len(await sql(queue, "SELECT id FROM financier_suggestions")) == 1


async def test_other_proposals_and_questions_are_left_alone(queue):  # noqa: F811
    await _text(queue, 1, "Зразок І.")
    await _text(queue, 2, "Зразок І.")
    await _text(queue, 3, "Перевод", amount="-9")
    await _text(queue, 4, "Перевод", amount="9", account=2, at="2026-01-05 09:00:01")
    await suggestions.ask_owner(1, {"question": "Что это?"})
    await _pass()
    model, pair, asked = await _open()
    assert (model["key"], pair["key"], _ids(asked)) == ("1", "transfer:3:4", [2])


async def test_new_questions_are_limited(queue, monkeypatch):  # noqa: F811
    monkeypatch.setattr(text_questions, "NEW_QUESTIONS", 2)
    for ident in range(1, 6):
        await _text(queue, ident, f"Зразок {ident}")
    assert [(await _pass())["asked"] for _ in range(4)] == [2, 4, 5, 5]


async def test_a_fresh_purchase_without_a_merchant_does_not_reach_the_model(queue, monkeypatch):  # noqa: F811
    await _text(queue, 1, "Зразок І.")
    await _pass()
    await _text(queue, 2, at=FRESH)
    await _text(queue, 3, "Зразок І.", at=FRESH)  # о таком получателе уже спросили
    ask, calls = _model(DONE)
    done = await engine_role._prepare_operation({"data": {"payload": {"tx_id": 2, "backlog": False}}}, CTX)
    assert isinstance(done, roles.Done)
    assert (await passes.daily_pass(CTX, ask))["failed"] == 0 and not calls
    await _pass(ask)
    assert [_ids(row) for row in await _open()] == [[1, 3], [2]] and not calls
    monkeypatch.setenv("FINANCIER_BACKLOG", "off")
    await _text(queue, 4, at=FRESH)
    await passes.daily_pass(CTX, ask)
    assert calls  # без очереди вопрос задать некому: прежний путь


async def test_blank_or_named_operations_have_no_text_group():
    tx = {"id": 1, "account_id": 1, "amount": "-3", "currency": "USD", "counterparty_raw": None, "description": " "}
    assert grouped([tx, {**tx, "description": CARD, "counterparty_raw": "Shop"}]) == ({}, {})
