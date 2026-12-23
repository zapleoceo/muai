"""Перевод между своими счетами: пара находится кодом, вопроса владельцу и вызова модели нет, решает владелец."""
from dataclasses import replace
from datetime import timedelta

import pytest
from dashboard.console.department import roles
from dashboard.console.financier import backlog, engine_role, review, suggestions
from financier_support import NOW, sql
from test_finance_explain_rules import tx
from test_financier_backlog import CTX as ONE_ACCOUNT
from test_financier_backlog import (  # noqa: F401 — фикстуры
    DONE,
    _add,
    _model,
    clock,
    queue,
)
from test_financier_engine import QUESTION
from vera_shared.finance.explain_rules import transfer_pairs

pytestmark = pytest.mark.asyncio
CTX = replace(ONE_ACCOUNT, refs={"mono:k1", "mono:k2"})


async def _leg(db, ident, amount, account=1, at="2026-01-05 09:00:00", name="Shop"):
    await _add(db, ident, name=name, amount=amount, at=at)
    await sql(db, "UPDATE fin_transactions SET account_id=:a WHERE id=:i", {"a": account, "i": ident})


async def _open(kind=None):
    return [r for r in await suggestions.open_list() if kind in (None, r["kind"])]


async def test_only_mutual_pairs_are_taken():
    pair = [tx(1, 1, "-100"), tx(2, 2, "100", minutes=1)]
    assert transfer_pairs(pair) == {1: 2, 2: 1}
    assert transfer_pairs([*pair, tx(3, 1, "-100", minutes=2)]) == {}  # у прихода два возможных расхода
    # Третья операция вне окна первой, но в окне второй: вторая неоднозначна, значит, и первая без пары.
    assert transfer_pairs([tx(1, 1, "-5"), tx(2, 2, "5", minutes=100), tx(3, 3, "-5", minutes=200)]) == {}


async def test_a_pair_is_one_proposal_without_the_model(queue):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2, at="2026-01-05 09:00:01")
    ask, calls = _model(DONE)
    assert (await backlog.dry_run(CTX, NOW))["outcome"] == {"own_transfer": 2}
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"own_transfer": 2} and state["left"] == 0 and not calls
    found, = await _open()
    assert (found["kind"], found["key"], found["payload"]["tx_ids"]) == ("explanation", "transfer:1:2", [1, 2])
    assert found["payload"]["evidence"] == {"amount": "7", "currency": "USD", "from_account_id": 1, "to_account_id": 2,
                                            "seconds_apart": 1}
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {}
    assert await sql(queue, "SELECT count(*) FROM fin_explanations") == [(0,)]  # объяснение даёт только владелец


@pytest.mark.parametrize("change", [
    "UPDATE fin_transactions SET account_id=1 WHERE id=2", "UPDATE fin_transactions SET amount=7.01 WHERE id=2",
    "UPDATE fin_transactions SET currency='UAH' WHERE id=2", "UPDATE fin_transactions SET at='2026-01-05 09:06:00' WHERE id=2",
    "UPDATE fin_accounts SET provider_ref='mono:foreign' WHERE id=2"])
async def test_anything_less_than_a_pair_goes_the_usual_way(queue, change):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2)
    await sql(queue, change)
    ask, calls = _model(DONE)
    state = await backlog.backlog_pass(CTX, ask)
    assert "own_transfer" not in state["result"] and calls and not await _open("explanation")


async def test_a_distant_rival_makes_a_close_pair_ambiguous(queue):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2)
    await _leg(queue, 3, "7", account=2, at="2026-01-05 10:00:00")
    ask, _ = _model(DONE)
    assert "own_transfer" not in (await backlog.backlog_pass(CTX, ask))["result"] and not await _open("explanation")


async def test_the_second_half_withdraws_an_earlier_question(queue, clock):  # noqa: F811
    await _leg(queue, 1, "-7", name=None)
    ask, _ = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    await suggestions.ask_owner(1, {"question": "Что это?"})
    await suggestions.ask_owner(5, {"question": "О другой операции"})
    clock.now += timedelta(hours=1)
    await _leg(queue, 2, "7", account=2, name=None)
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"own_transfer": 2}  # разобранная раньше операция вернулась в очередь сама
    assert {(r["kind"], r["tx_id"]) for r in await _open()} == {("question", 5), ("explanation", 1)}
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {}


async def test_a_rejected_pair_is_reviewed_once_as_usual(queue, clock):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2)
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    clock.now += timedelta(hours=1)
    assert await suggestions.reject((await _open())[0]["id"])
    clock.now += timedelta(hours=1)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"reviewed": 2} and len(calls) == 2
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and not await _open()


async def test_the_owner_rule_is_stronger_than_a_pair(queue):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2)
    await sql(queue, "INSERT INTO fin_explain_rules (id, pattern, created_at) VALUES (1, 'shop', '2026-01-01')")
    ask, calls = _model(DONE)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"explained": 2}
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and not calls and not await _open()


async def test_the_engine_finds_a_pair_that_came_during_the_review(queue):  # noqa: F811
    await _leg(queue, 1, "-7")
    row = {"data": {"payload": {"tx_id": 1, "backlog": False}}}
    request = await engine_role._prepare_operation(row, CTX)
    asked = await engine_role._apply_operation({**row, "memo": request.memo}, QUESTION, CTX)
    await _leg(queue, 2, "7", account=2)
    again = await engine_role._apply_operation({**row, "memo": asked.memo}, DONE, CTX)
    assert again.memo == {}
    done = await engine_role._prepare_operation(row, CTX)
    assert isinstance(done, roles.Done)
    await done.effect()
    assert [r["kind"] for r in await _open()] == ["explanation"]
    assert (await suggestions.seen("tx:1"))["fingerprint"].startswith("d:")


async def test_the_daily_pass_does_not_ask_the_model_either(queue):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2)
    ask, calls = _model(DONE)
    operation = await backlog._one(CTX, 1)
    assert (await review.review_tx(operation, CTX, ask))["reason"] == "own_transfer" and not calls
