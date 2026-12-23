"""Перевод между своими счетами: пара находится кодом, вопроса владельцу и вызова модели нет, решает владелец."""
from dataclasses import replace
from datetime import timedelta

import pytest
from dashboard.console.department import roles
from dashboard.console.financier import (
    backlog,
    deps_ledger,
    engine_role,
    own_transfer,
    review,
    suggestions,
)
from dashboard.console.financier.deps import Unavailable
from dashboard.console.studio_team import state as st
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


@pytest.mark.parametrize("source", ["transactions", "opposite"])
async def test_a_dry_run_tells_an_unavailable_ledger_from_an_empty_queue(queue, monkeypatch, source):  # noqa: F811
    empty = await backlog.dry_run(CTX, NOW)
    assert (empty["available"], empty["queue"], empty["left"]) == (True, 0, 0)
    await _leg(queue, 1, "-7")

    async def away(*_, **__):
        return Unavailable("F1")
    monkeypatch.setattr(deps_ledger, source, away)
    assert isinstance(await own_transfer.unreviewed(CTX.refs), Unavailable)
    report = await backlog.dry_run(CTX, NOW)
    assert (report["available"], report["error"], report["queue"], report["dep"]) == (False, "источник недоступен", None, "F1")
    assert not {"left", "outcome", "total"} & report.keys()  # нулей, похожих на пустую очередь, нет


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


STRONG = {
    "rule": "INSERT INTO fin_explain_rules (id, pattern, created_at) VALUES (1, 'salon', '2026-01-01')",
    "purpose": "UPDATE fin_transactions SET description='Зарплата за декабрь' WHERE id=2",
    "answer": "INSERT INTO fin_explanations (tx_id, explanation, explained_at) VALUES (2, 'Долг друга', '2026-01-06')",
}


async def _strong_second_half(db, monkeypatch, kind):
    if kind == "plan":
        real = review.plan_item_for
        item = {"id": 31, "title": "Аренда", "amount": "7", "due_on": None}
        monkeypatch.setattr(review, "plan_item_for", lambda tx, feed: item if tx["id"] == 2 else real(tx, feed))
    elif kind == "receipt":
        async def linked(tx_id):
            return [{"event_id": 9, "amount": "7", "currency": "USD"}] if tx_id == 2 else []
        monkeypatch.setattr(review.deps, "linked_receipts", linked)
    else:
        await sql(db, STRONG[kind])


@pytest.mark.parametrize("kind", ["rule", "purpose", "answer", "plan", "receipt"])
@pytest.mark.parametrize("first", [1, 2])
async def test_one_strong_half_is_enough_to_drop_the_pair(queue, monkeypatch, kind, first):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2, name="Salon")
    await suggestions.suggest("explanation", "2", {"explanation": "Ответ модели"}, tx_id=2)
    await suggestions.ask_owner(2, {"question": "Что это?"})
    await _strong_second_half(queue, monkeypatch, kind)
    ask, _ = _model(DONE)
    for ident in (first, 3 - first):
        result = await review.review_tx(await backlog._one(CTX, ident), CTX, ask)
        assert result["reason"] != "own_transfer"
    opened = {(r["kind"], r["key"]) for r in await _open()}
    assert not any(key.startswith("transfer:") for _, key in opened)
    assert ("explanation", "2") in opened and any(kind == "question" for kind, _ in opened)


@pytest.mark.parametrize("first", [1, 2])
async def test_a_payment_named_by_the_bank_is_not_a_transfer(queue, first):  # noqa: F811
    await _leg(queue, 1, "-7", name=None)
    await _leg(queue, 2, "7", account=2)
    ask, _ = _model(DONE)
    assert (await review.review_tx(await backlog._one(CTX, first), CTX, ask))["reason"] == "own_transfer"
    await sql(queue, "UPDATE fin_transactions SET description='За просрочення по кредиту' WHERE id=1")
    reasons = {ident: (await review.review_tx(await backlog._one(CTX, ident), CTX, ask))["reason"]
               for ident in (first, 3 - first)}
    assert reasons[1] == "bank_rule" and reasons[2] != "own_transfer"
    assert not any(r["key"].startswith("transfer:") for r in await _open())


async def test_a_later_explanation_retracts_the_proposal_once(queue, clock):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2, name="Salon")
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    assert len(await _open("explanation")) == 1
    clock.now += timedelta(hours=1)
    await sql(queue, STRONG["rule"])
    await review.review_tx(await backlog._one(CTX, 2), CTX, ask)
    assert not await _open("explanation")
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"reviewed": 1} and len(calls) == 1
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {}


async def test_the_engine_retracts_in_one_transaction(queue):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2, name="Salon")
    await backlog.backlog_pass(CTX, _model(DONE)[0])
    await sql(queue, STRONG["rule"])
    done = await engine_role._prepare_operation({"data": {"payload": {"tx_id": 2, "backlog": False}}}, CTX)
    with pytest.raises(RuntimeError):
        async with st.atomic():
            await done.effect()
            raise RuntimeError("rollback")
    assert await suggestions.seen("transfer:1:2:1") and len(await _open("explanation")) == 1
    async with st.atomic():
        await done.effect()
    assert not await suggestions.seen("transfer:1:2:1") and not await _open("explanation")


@pytest.mark.parametrize("late", ["purpose", "third"])
async def test_a_pair_that_is_no_longer_true_expires_once(queue, clock, late):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2, name="Salon")
    await _leg(queue, 5, "-9")
    await _leg(queue, 6, "9", account=2)
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    await suggestions.suggest("explanation", "1", {"explanation": "Ответ модели"}, tx_id=1)
    clock.now += timedelta(hours=1)
    if late == "purpose":
        await sql(queue, STRONG["purpose"])
    else:
        await _leg(queue, 3, "-7", at="2026-01-05 09:30:00")
    result = (await backlog.backlog_pass(CTX, ask))["result"]
    assert "own_transfer" not in result and sum(result.values()) == (2 if late == "purpose" else 3) and calls
    assert {r["key"] for r in await _open("explanation")} == {"1", "transfer:5:6"}  # верная пара не тронута
    spent = len(calls)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and len(calls) == spent


@pytest.mark.parametrize("decision", ["reject", "accepted"])
async def test_a_decided_pair_is_not_touched(queue, decision):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2)
    ask, _ = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    if decision == "reject":
        await suggestions.reject((await _open())[0]["id"])
    else:
        await sql(queue, "UPDATE financier_suggestions SET status='accepted'")
    before = await sql(queue, "SELECT id, status FROM financier_suggestions")
    await sql(queue, STRONG["purpose"])
    await backlog.backlog_pass(CTX, ask)
    assert await sql(queue, "SELECT id, status FROM financier_suggestions WHERE key LIKE 'transfer:%'") == before


@pytest.mark.parametrize("left", [1, 2])
async def test_an_account_out_of_scope_expires_the_pair(queue, left):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2)
    ask, _ = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    await backlog.backlog_pass(replace(CTX, refs={f"mono:k{left}"}), ask)
    assert not await _open("explanation")


@pytest.mark.parametrize("broken", ["operation", "pairs", "other half"])
async def test_an_unavailable_ledger_does_not_expire_the_pair(queue, monkeypatch, broken):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2)
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    real = deps_ledger.transactions

    async def flaky(refs, **filters):
        fails = {"operation": "tx_id" in filters, "pairs": False, "other half": filters.get("tx_id") == 2}[broken]
        return Unavailable("F1") if fails else await real(refs, **filters)

    async def no_pairs(*_):
        return Unavailable("F1")
    with monkeypatch.context() as down:
        down.setattr(deps_ledger, "transactions", flaky)
        if broken == "pairs":
            down.setattr(deps_ledger, "opposite", no_pairs)
        await backlog.backlog_pass(CTX, ask)
    assert [r["key"] for r in await _open("explanation")] == ["transfer:1:2"]
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and not calls


async def test_a_review_without_the_other_half_waits_for_it(queue, monkeypatch):  # noqa: F811
    await _leg(queue, 1, "-7")
    await _leg(queue, 2, "7", account=2)
    ask, _ = _model(DONE)
    real = deps_ledger.transactions

    async def flaky(refs, **filters):
        return Unavailable("F1") if filters.get("tx_id") == 2 else await real(refs, **filters)

    async def review_first():
        monkeypatch.setattr(deps_ledger, "transactions", flaky)
        result = await review.review_tx(await backlog._one(CTX, 1), CTX, ask)
        monkeypatch.setattr(deps_ledger, "transactions", real)
        return result

    assert "F1" in (await review_first())["missing"]
    assert not [r for r in await _open("explanation") if r["key"] == "transfer:1:2"]
    assert 1 in await own_transfer.unreviewed(CTX.refs)  # пара не забыта, хотя операция разобрана
    await backlog.backlog_pass(CTX, ask)
    assert "transfer:1:2" in {r["key"] for r in await _open("explanation")}
    await review_first()
    assert "transfer:1:2" in {r["key"] for r in await _open("explanation")}  # готовое предложение не снято
