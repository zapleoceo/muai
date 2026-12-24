"""Правила из ответов владельца, пары переводов и вопросы без контрагента в одном проходе. Данные выдуманы."""
from datetime import timedelta

import pytest
from dashboard.console.financier import journal, suggestions
from financier_support import NOW, sql
from test_financier_own_transfer import _leg
from test_financier_owner_rules import rules_db  # noqa: F401 — фикстура
from test_financier_text_questions import (  # noqa: F401 — фикстура clock
    DONE,
    _answer,
    _ids,
    _model,
    _open,
    _pass,
    _text,
    clock,
)
from vera_shared.finance import explain_repo

pytestmark = pytest.mark.asyncio
HOUR = timedelta(hours=1)


async def test_a_rule_closes_a_question_and_its_revocation_asks_again(rules_db, clock):  # noqa: F811
    await _leg(rules_db, 1, "-7", name="Кава Зразок")
    await _text(rules_db, 2, "Кава Зразок", amount="-8")
    await _answer(rules_db, 1, "Кава", NOW + HOUR)
    ask, calls = _model(DONE)
    clock.now = NOW + 2 * HOUR
    state = await _pass(ask)
    # правило из ответа требует названного получателя: слова описания его не заменяют
    assert state["owner_rules"] == 1 and state["result"] == {"explained": 1, "no_data": 1}
    first, = await _open()
    assert (first["kind"], _ids(first)) == ("question", [2])

    await sql(rules_db, "INSERT INTO fin_explain_rules (pattern, explanation, created_at) VALUES ('кава', 'Кава', :at)",
              {"at": NOW + 3 * HOUR})  # прежнее правило владельца по подстроке смотрит и в описание
    clock.now = NOW + 4 * HOUR
    assert (await _pass(ask))["result"] == {"explained": 1, "unchanged": 1} and not await _open()
    assert await journal.refused_in([2]) == set()  # вопрос закрыл код, а не владелец

    clock.now = NOW + 5 * HOUR
    (rule,), = await sql(rules_db, "SELECT id FROM fin_explain_rules WHERE source_ref IS NULL")
    assert await explain_repo.revoke_rule(rule)
    clock.now = NOW + 6 * HOUR
    assert (await _pass(ask))["result"] == {"no_data": 1, "unchanged": 1}
    again, = await _open()
    assert (again["key"], _ids(again)) == (f"{first['key']}#2", [2])
    assert (await _pass(ask))["result"] == {} and await _open() == [again] and not calls


async def test_a_contested_pair_leaves_a_question_until_the_pair_is_clear(rules_db, clock):  # noqa: F811
    await _text(rules_db, 1, "Іван Зразок", amount="-7")
    await _leg(rules_db, 2, "7", account=2, name="Salon")
    await _leg(rules_db, 3, "9", account=2, at="2026-01-08 09:00:00", name="Salon")
    ask, _ = _model(DONE)
    assert (await _pass(ask))["result"] == {"own_transfer": 2, "reviewed": 1}
    assert [row["key"] for row in await _open()] == ["transfer:1:2"]

    await _answer(rules_db, 3, "Повернення", NOW + HOUR)
    clock.now = NOW + 2 * HOUR
    state = await _pass(ask)  # правило объясняет вторую половину: пара спорная, о первой остаётся спросить
    assert state["owner_rules"] == 1 and state["result"] == {"explained": 2, "no_data": 1}
    rule, = await explain_repo.rules()
    opened = {row["key"]: row for row in await _open()}
    offer, question = opened.pop(f"owner_rule:{rule.id}:2"), *opened.values()
    assert offer["tx_id"] == 2 and (question["kind"], _ids(question)) == ("question", [1])
    assert await suggestions.rejections(["transfer:1:2"]) == {}  # снята кодом: отказом не считается

    clock.now = NOW + 3 * HOUR
    assert await explain_repo.revoke_rule(rule.id)
    clock.now = NOW + 4 * HOUR
    assert (await _pass(ask))["result"] == {"own_transfer": 1, "unchanged": 1}
    pair, = await _open()
    assert pair["key"] == "transfer:1:2" and await journal.refused_in([1]) == set()

    clock.now = NOW + 5 * HOUR
    assert await suggestions.reject(pair["id"])  # отказ владельца: пары нет, вопрос задаётся заново
    clock.now = NOW + 6 * HOUR
    assert (await _pass(ask))["result"] == {"no_data": 1, "reviewed": 1}
    again, = await _open()
    assert (again["key"], _ids(again)) == (f"{question['key']}#2", [1])
