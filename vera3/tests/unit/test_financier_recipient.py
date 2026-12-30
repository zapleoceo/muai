"""Ответ владельца переходит к таким же операциям, только если источник назвал получателя. Данные выдуманы."""
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from dashboard.console.financier import suggestions
from financier_support import NOW, sql
from test_financier_backlog import CTX as ONE_ACCOUNT
from test_financier_backlog import (  # noqa: F401 — фикстура clock
    DONE,
    _add,
    _asked,
    _model,
    _run,
    clock,
)
from test_financier_owner_rules import _answer, rules_db  # noqa: F401 — фикстура
from vera_shared.finance import explain_answers, explain_owner_rules
from vera_shared.finance.explain_rules import identifies, recipient

pytestmark = pytest.mark.asyncio
CTX = replace(ONE_ACCOUNT, refs={"mono:k1", "mono:k2"})
HOUR = timedelta(hours=1)
HIDDEN = "4441 11** **** 1234"
EXPLAIN = json.dumps({"tool": "suggest.explanation", "args": {"explanation": "Долг"}})


async def _named(db, ident, name, description=None):
    await _add(db, ident, name=name, amount=f"-{ident}")
    await sql(db, "UPDATE fin_transactions SET description = :d WHERE id = :i", {"d": description, "i": ident})


async def _pass(clock, ask):  # noqa: F811
    clock.now += HOUR
    return (await _run(CTX, ask))["result"]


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
    assert await _asked() == [1, 2, 3, 4, 5]
    await _answer(rules_db, 1, "Продукты", clock.now + HOUR / 2)
    await _answer(rules_db, 4, "Ужин", clock.now + HOUR / 2)
    await _pass(clock, ask)
    assert await _asked() == [3, 5]  # вторую покупку у того же магазина объяснило правило, одинаковые слова банка — нет
    assert [rule.pattern for rule in await explain_owner_rules.rules()] == ["shop one"]


async def test_the_answer_about_a_hidden_account_stays_with_its_operation(rules_db, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _named(rules_db, ident, HIDDEN)
    ask, _ = _model(DONE)
    assert await _pass(clock, ask) == {"known_group": 2, "pending": 1, "wait": 2}
    await _answer(rules_db, 1, "Долг", clock.now + HOUR / 2)
    assert await _pass(clock, ask) == {"explained": 1}
    assert await _asked() == [2, 3] and await explain_owner_rules.rules() == []
    await _named(rules_db, 4, HIDDEN)
    await _pass(clock, ask)
    assert await _asked() == [2, 3, 4]


async def test_an_earlier_rule_with_a_number_explains_nothing(rules_db, clock):  # noqa: F811
    await _named(rules_db, 1, HIDDEN)
    assert await explain_answers.add_rule(HIDDEN, "Долг", "out", "USD", account_id=1, source_ref="tx:9@a", answered_at=NOW)
    ask, calls = _model(DONE)
    assert await _pass(clock, ask) == {"pending": 1} and calls and await _asked() == [1]


async def test_a_model_explanation_of_a_hidden_account_covers_one_operation(rules_db, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _named(rules_db, ident, HIDDEN)
    ask, calls = _model(EXPLAIN, DONE)
    assert await _pass(clock, ask) == {"known_group": 2, "pending": 1, "wait": 2}
    offer, = await suggestions.open_list()
    assert offer["tx_id"] == 1 and "similar" not in offer["payload"]
    assert await suggestions.reject(offer["id"])  # отказ относится к одной операции
    assert await _pass(clock, ask) == {} and await suggestions.open_list() == [] and await _asked() == [1, 2, 3]
    await _named(rules_db, 4, HIDDEN)
    assert await _pass(clock, ask) == {"known_group": 1} and len(calls) == 2


@pytest.mark.parametrize("name, expected", [
    ("FACEBK *AB1CD2EF42", "facebk"), ("facebk*XYZKLMNP42", "facebk"), ("FACEBK * 7Q8W9ERT42", "facebk"),
    ("facebk", "facebk"), ("FACEBK *SHOPNAME", "facebk *shopname"), ("FACEBK *AB1CD2EF42 fb.me/ads", "facebk *ab1cd2ef42 fb.me/ads"),
    ("PAYPAL *SHOP12345", "paypal *shop12345"), ("Shop  ONE ", "shop one"), (None, "")])
def test_only_the_facebook_charge_code_is_dropped(name, expected):
    assert recipient(name) == expected and recipient(expected) == expected
