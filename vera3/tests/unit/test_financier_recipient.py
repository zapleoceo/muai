"""Ответ владельца переходит к похожим операциям, только если источник назвал получателя. Данные выдуманы."""
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from dashboard.console.financier import (
    backlog,
    backlog_answers,
    suggestion_groups,
    suggestions,
)
from financier_support import NOW, sql
from test_financier_owner_rules import _answer, rules_db  # noqa: F401 — фикстура
from test_financier_pair_questions import ASK
from test_financier_text_questions import (  # noqa: F401 — фикстура clock
    CTX,
    DONE,
    _add,
    _model,
    _open,
    clock,
)
from vera_shared.finance import explain_answers, explain_owner_rules
from vera_shared.finance.explain_rules import identifies, recipient

pytestmark = pytest.mark.asyncio
HOUR = timedelta(hours=1)
HIDDEN = "4441 11** **** 1234"
EXPLAIN = json.dumps({"tool": "suggest.explanation", "args": {"explanation": "Долг"}})


async def _named(db, ident, name, description=None):
    await _add(db, ident, name=name, amount=f"-{ident}")
    await sql(db, "UPDATE fin_transactions SET description = :d WHERE id = :i", {"d": description, "i": ident})


async def _pass(clock, ask):  # noqa: F811
    clock.now += HOUR
    return (await backlog.backlog_pass(CTX, ask))["result"]


@pytest.mark.parametrize("name,expected", [
    ("Shop One", True), ("Іван З.", True), ("PAYPAL *SHOP 12", True), ("Іван 4441****1234", True), ("Cà phê 24", True),
    (None, False), ("  ", False), (HIDDEN, False), ("*1234", False), ("Visa ****1234", False), ("На карту *1234", False),
    ("Счёт •••• 1234", False), ("UA12****3456", False), ("XXXX1234", False), ("4441111122223333", False),
    ("PAYPAL *1234", True), ("ГУК у Зразковій обл/18050400", True), ("Nguyễn Văn Zrazok", True), ("Salon", True),
    ("Перевод Іван З.", True), ("Debit card *1234", False), ("GB29NWBK****1234", False), ("GB29 NWBK 6016 1331 9268 19", False),
    ("Visa Gold ****1234", False), ("Monobank *1234", False), ("Карта", False), ("Visa", False), ("Перевод", False),
    ("Card purchase", False), ("Debit card", False), ("Оплата", False), ("Покупка", False), ("Перевод на карту", False),
    ("Платёж", False), ("Платіж", False), ("Переказ", False), ("Купівля", False), ("Переказ на картку", False),
    ("Payment", False), ("Bank transfer", False), ("POS purchase", False), ("Thanh toán", False), ("Thanh toán QR", False),
    ("Chuyển khoản", False), ("CHUYEN KHOAN", False), ("Thẻ ghi nợ *1234", False), ("Giao dịch", False), ("Mua hàng", False),
    ("АТБ", True), ("H&M", True), ("7-Eleven", True), ("Lê An", True), ("TRAN VAN A", True), ("ФОП Зразок", True),
    ("Карта клиента *1234", False), ("Карта МИР *1234", False), ("Рахунок ФОП **1234", False), ("Amex *1234", False),
    ("American Express *1234", False), ("МИР *1234", False), ("Карта Зразок 1234", False), ("Thẻ Zrazok *1234", False),
    ("The Zrazok *1234", True), ("Tài khoản Zrazok *1234", False), ("Переказ коштів", False), ("Перевод средств", False),
    ("Фізична особа", False), ("Клиент", False), ("Зарплата", False), ("N/A", False)])
async def test_a_number_is_not_a_recipient(name, expected):
    assert identifies(name) is expected


@pytest.mark.parametrize("text", ["Оплата QR", "Card purchase", "Thanh toán QR"])
async def test_only_the_recipient_field_carries_the_answer(rules_db, clock, text):  # noqa: F811
    for ident, name in enumerate(("Shop One", "Shop One", "Shop Two"), start=1):
        await _named(rules_db, ident, name, text)
    for ident in (4, 5):  # два разных продавца, источник назвал только общий вид операции
        await _named(rules_db, ident, None, text)
    ask, _ = _model(DONE)
    await _pass(clock, ask)
    await _answer(rules_db, 1, "Продукты", clock.now + HOUR / 2)
    await _answer(rules_db, 4, "Ужин", clock.now + HOUR / 2)
    await _pass(clock, ask)
    offers = {row["tx_id"]: row["payload"]["explanation"] for row in await _open("explanation")}
    assert offers == {2: "Продукты"}
    asked, = await _open("question")
    assert asked["payload"]["tx_ids"] == [5] and "similar" not in asked["payload"]
    assert [rule.pattern for rule in await explain_owner_rules.rules()] == ["shop one"]


async def test_the_answer_about_a_hidden_account_stays_with_its_operation(rules_db, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _named(rules_db, ident, HIDDEN)
    ask, _ = _model(ASK, DONE)
    assert await _pass(clock, ask) == {"known_group": 2, "reviewed": 1}
    asked, = await _open()
    assert asked["payload"]["similar"]["tx_ids"] == [1, 2, 3]
    await _answer(rules_db, 1, "Долг", clock.now + HOUR / 2)
    assert await _pass(clock, ask) == {"explained": 1}
    asked, = await _open()
    assert (asked["kind"], asked["payload"]["similar"]["tx_ids"]) == ("question", [2, 3])
    assert await explain_owner_rules.rules() == []
    assert await _pass(clock, ask) == {} and await _open() == [asked]
    await _named(rules_db, 4, HIDDEN)
    await _pass(clock, ask)
    asked, = await _open()
    assert asked["payload"]["similar"]["tx_ids"] == [2, 3, 4]


async def test_an_earlier_offer_for_a_hidden_account_is_withdrawn(rules_db, clock):  # noqa: F811
    for ident in (1, 2):
        await _named(rules_db, ident, HIDDEN)
    await _pass(clock, _model(DONE)[0])
    await _answer(rules_db, 1, "Долг", clock.now + HOUR / 2)
    (group, answer), = (await backlog_answers.answers(CTX.refs)).items()
    await suggestion_groups.share_answer(group, replace(answer, shared=True))  # так было до проверки получателя
    assert len(await _open("explanation")) == 1
    ask, _ = _model(ASK, DONE)
    assert await _pass(clock, ask) == {"explained": 1, "reviewed": 1}
    asked, = await _open()
    assert (asked["kind"], asked["payload"]["similar"]["tx_ids"]) == ("question", [2])
    assert await _pass(clock, ask) == {} and await _open() == [asked]


async def test_an_earlier_rule_with_a_number_explains_nothing(rules_db, clock):  # noqa: F811
    await _named(rules_db, 1, HIDDEN)
    assert await explain_answers.add_rule(HIDDEN, "Долг", "out", "USD", account_id=1, source_ref="tx:9@a", answered_at=NOW)
    ask, calls = _model(DONE)
    assert await _pass(clock, ask) == {"reviewed": 1} and calls and not await _open()


async def test_a_model_explanation_of_a_hidden_account_covers_one_operation(rules_db, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _named(rules_db, ident, HIDDEN)
    ask, calls = _model(EXPLAIN, DONE)
    assert await _pass(clock, ask) == {"known_group": 2, "reviewed": 1}
    offer, = await _open("explanation")
    assert offer["tx_id"] == 1 and "similar" not in offer["payload"]
    asked, = await _open("question")
    assert asked["payload"]["similar"]["tx_ids"] == [2, 3]
    assert await suggestions.reject(offer["id"])  # отказ относится к одной операции
    assert await _pass(clock, ask) == {} and await _open() == [asked]
    await _named(rules_db, 4, HIDDEN)
    assert await _pass(clock, ask) == {"known_group": 1} and len(calls) == 2
    asked, = await _open()
    assert (asked["kind"], asked["payload"]["similar"]["tx_ids"]) == ("question", [2, 3, 4])


async def test_the_answer_withdraws_only_the_explanation_of_its_operation(rules_db, clock):  # noqa: F811
    for ident in (1, 2):
        await _named(rules_db, ident, HIDDEN)
    ask, calls = _model(EXPLAIN, DONE)
    await _pass(clock, ask)
    asked, = await _open("question")
    await _answer(rules_db, 1, "Подарок", clock.now + HOUR / 2)
    assert await _pass(clock, ask) == {"explained": 1} and await _open() == [asked] and len(calls) == 2


async def test_an_earlier_group_explanation_is_narrowed_to_its_operation(rules_db, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _named(rules_db, ident, HIDDEN)
    ask, calls = _model(DONE)
    await _pass(clock, ask)
    await sql(rules_db, "DELETE FROM financier_suggestions")
    await suggestions.suggest("explanation", "1", {"explanation": "Долг", "similar": {"tx_ids": [1, 2, 3]}}, tx_id=1)
    assert await _pass(clock, ask) == {"known_group": 2} and len(calls) == 1
    offer, = await _open("explanation")
    assert (offer["key"], offer["payload"]) == ("1", {"explanation": "Долг"})
    asked, = await _open("question")
    assert asked["payload"]["similar"]["tx_ids"] == [2, 3]
    assert await sql(rules_db, "SELECT status, decided_by FROM financier_suggestions WHERE key LIKE 'past:%'") == [
        ("rejected", "financier:revision")]
    before = await _open()
    assert await _pass(clock, ask) == {} and await _open() == before


async def test_offers_of_a_rule_that_no_longer_fits_become_one_question(rules_db, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _named(rules_db, ident, HIDDEN)
    await _named(rules_db, 5, "Shop One")
    old = await explain_answers.add_rule(HIDDEN, "Долг", "out", "USD", account_id=1, source_ref="tx:9@a", answered_at=NOW)
    assert await explain_answers.add_rule("Shop One", "Продукты", "out", "USD", account_id=1, source_ref="tx:9@b", answered_at=NOW)
    await _answer(rules_db, 1, "Долг", clock.now)
    ask, calls = _model(DONE)
    await _pass(clock, ask)
    await sql(rules_db, "DELETE FROM financier_suggestions WHERE kind = 'question'")
    kept, = await _open()
    assert kept["tx_id"] == 5
    offer = {"rule_id": old, "explanation": "Долг", "source_ref": "tx:9@a", "version": 1, "answered_at": NOW}
    for ident in (2, 3):  # так было, пока номер считался получателем
        assert await suggestions.rule_offer(ident, offer)
    spent = len(calls)
    assert await _pass(clock, ask) == {"known_group": 2} and len(calls) == spent
    assert await _open("explanation") == [kept]
    asked, = await _open("question")
    assert asked["payload"]["similar"]["tx_ids"] == [2, 3]
    assert await sql(rules_db, "SELECT id, explanation FROM fin_transactions WHERE status IS NOT NULL") == [(1, "Долг")]
    assert await suggestions.reject(asked["id"])
    before = await sql(rules_db, "SELECT * FROM financier_suggestions ORDER BY id")
    for _ in range(2):
        assert await _pass(clock, ask) == {}
    assert await sql(rules_db, "SELECT * FROM financier_suggestions ORDER BY id") == before


@pytest.mark.parametrize("name, expected", [
    ("FACEBK *AB1CD2EF42", "facebk"), ("facebk*XYZKLMNP42", "facebk"), ("FACEBK * 7Q8W9ERT42", "facebk"),
    ("facebk", "facebk"), ("FACEBK *SHOPNAME", "facebk *shopname"), ("FACEBK *AB1CD2EF42 fb.me/ads", "facebk *ab1cd2ef42 fb.me/ads"),
    ("PAYPAL *SHOP12345", "paypal *shop12345"), ("Shop  ONE ", "shop one"), (None, "")])
def test_only_the_facebook_charge_code_is_dropped(name, expected):
    assert recipient(name) == expected and recipient(expected) == expected
