"""Операции без контрагента: предложение по тексту банка или один вопрос на группу, без модели. Данные выдуманы."""
from dataclasses import replace
from datetime import timedelta

import pytest
from dashboard.console.department import roles
from dashboard.console.financier import (
    backlog,
    engine_role,
    passes,
    suggestions,
    text_questions,
)
from dashboard.console.financier.text_groups import grouped
from financier_support import NOW, sql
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
    assert [_ids(row) for row in await _open()] == [[*range(1, 13), 17], [14, 15, 16], [13, 18]] and not calls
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


async def test_the_answer_of_the_owner_reaches_the_group(queue, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _text(queue, ident, "Зразок І.", amount=f"-{ident}")  # текст банка называет получателя
    await _pass()
    await _answer(queue, 1, "Проезд", NOW + timedelta(hours=1))
    clock.now = NOW + timedelta(hours=2)
    await _pass()
    offer, = await _open()
    assert (offer["kind"], offer["payload"]["source"], _ids(offer)) == ("explanation", "owner_answer", [2, 3])
    await _pass()
    assert await _open() == [offer]
    assert await suggestions.reject(offer["id"])
    await _pass()
    asked, = await _open()
    assert asked["kind"] == "question" and _ids(asked) == [2, 3]
    await _pass()
    assert await _open() == [asked]


@pytest.mark.parametrize("text", [CARD, "Возврат по карте · Bybit", "Перевод", "Переказ на картку", "deposit TRX"])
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
        asked, = await _open()  # та же сумма могла быть в другом месте: ответ остальным не предлагается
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


async def test_a_refused_question_is_not_asked_again(queue):  # noqa: F811
    for ident, amount in ((1, "-3"), (2, "-3"), (3, "-5")):
        await _text(queue, ident, amount=amount)
    await _pass()
    for row in await _open():
        assert await suggestions.reject(row["id"])
    kept = await sql(queue, "SELECT * FROM financier_suggestions ORDER BY id")
    state = await _pass()
    assert not await _open() and (state["unknown"], state["asked"]) == (3, 0)
    await _text(queue, 4)  # та же группа: владелец уже отказался
    await _text(queue, 5, amount="-9")  # новая сумма: о ней ещё не спрашивали
    await _pass()
    asked, = await _open()
    assert _ids(asked) == [5] and asked["key"].endswith("#2")
    assert (await sql(queue, "SELECT * FROM financier_suggestions ORDER BY id"))[:2] == kept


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
