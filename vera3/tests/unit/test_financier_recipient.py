"""Ответ владельца переходит к похожим операциям, только если источник назвал получателя. Данные выдуманы."""
from dataclasses import replace
from datetime import timedelta

import pytest
from dashboard.console.financier import backlog, backlog_queue, owner_rules, suggestions
from financier_support import NOW, sql
from test_financier_owner_rules import rules_db  # noqa: F401 — фикстура
from test_financier_pair_questions import ASK
from test_financier_text_questions import (  # noqa: F401 — фикстура clock
    CTX,
    DONE,
    _add,
    _answer,
    _model,
    _open,
    clock,
)
from vera_shared.finance import explain_repo
from vera_shared.finance.explain_rules import identifies

pytestmark = pytest.mark.asyncio
HOUR = timedelta(hours=1)
HIDDEN = "4441 11** **** 1234"


async def _named(db, ident, name, description=None):
    await _add(db, ident, name=name, amount=f"-{ident}")
    await sql(db, "UPDATE fin_transactions SET description = :d WHERE id = :i", {"d": description, "i": ident})


async def _pass(clock, ask):  # noqa: F811
    clock.now += HOUR
    return (await backlog.backlog_pass(CTX, ask))["result"]


@pytest.mark.parametrize("name,expected", [
    ("Shop One", True), ("Іван З.", True), ("PAYPAL *SHOP 12", True), ("Іван 4441****1234", True), ("Cà phê 24", True),
    (None, False), ("  ", False), (HIDDEN, False), ("*1234", False), ("Visa ****1234", False), ("На карту *1234", False),
    ("Счёт •••• 1234", False), ("UA12****3456", False), ("XXXX1234", False), ("4441111122223333", False)])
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
    assert [rule.pattern for rule in await explain_repo.rules()] == ["shop one"]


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
    assert await explain_repo.rules() == [] and await owner_rules.learn(CTX.refs) == 0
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
    (group, answer), = (await backlog_queue.answers(CTX.refs)).items()
    await suggestions.share_answer(group, replace(answer, shared=True))  # так было до проверки получателя
    assert len(await _open("explanation")) == 1
    ask, _ = _model(ASK, DONE)
    assert await _pass(clock, ask) == {"explained": 1, "reviewed": 1}
    asked, = await _open()
    assert (asked["kind"], asked["payload"]["similar"]["tx_ids"]) == ("question", [2])
    assert await _pass(clock, ask) == {} and await _open() == [asked]


async def test_an_earlier_rule_with_a_number_explains_nothing(rules_db, clock):  # noqa: F811
    await _named(rules_db, 1, HIDDEN)
    assert await explain_repo.add_rule(HIDDEN, "Долг", "out", "USD", account_id=1, source_ref="tx:9@a", answered_at=NOW)
    ask, calls = _model(DONE)
    assert await _pass(clock, ask) == {"reviewed": 1} and calls and not await _open()
