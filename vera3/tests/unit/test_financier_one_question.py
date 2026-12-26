"""Один продавец с меняющимся номером заказа: один вопрос на все операции. Данные выдуманы."""
import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from dashboard.console.financier import (
    backlog,
    journal,
    one_question,
    open_questions,
    pair_questions,
    suggestions,
)
from dashboard.console.financier.matching import account_group
from dashboard.console.financier.question_text import Operation, question
from dashboard.console.financier.tables import REVISION
from financier_support import NOW, sql
from test_financier_backlog import (  # noqa: F401 — фикстуры
    DONE,
    _add,
    _answer,
    _model,
    clock,
)
from test_financier_owner_rules import rules_db  # noqa: F401 — фикстура
from test_financier_passes import CTX
from vera_shared.finance import explain_owner_rules
from vera_shared.finance.recipient_name import numbered, recipient, seller, seller_name

HOUR = timedelta(hours=1)
ASK = json.dumps({"tool": "owner.ask", "args": {"question": "Операция №7, confirmed=0?"}})
EXPLAIN = json.dumps({"tool": "suggest.explanation", "args": {"explanation": "Поездка"}})
RIDE = "Grab* A-9HELMW{}GWM9MAV"


async def _ride(db, *idents):
    for ident in idents:
        await _add(db, ident, name=RIDE.format(ident), amount=f"-{ident}", at=f"2026-01-{ident:02} 09:00:00")


async def _pass(clock, ask):  # noqa: F811
    clock.now += HOUR
    return (await backlog.backlog_pass(CTX, ask))["result"]


async def _open():
    return sorted((row["kind"], tuple(sorted(journal.named_in(row)))) for row in await suggestions.open_list())


async def _stable(db, clock, ask):  # noqa: F811
    before = await sql(db, "SELECT * FROM financier_suggestions ORDER BY id")
    for _ in range(2):
        await _pass(clock, ask)
    assert await sql(db, "SELECT * FROM financier_suggestions ORDER BY id") == before


@pytest.mark.parametrize(("name", "group", "shown"), [
    ("Grab* A-9HELMWSGWM9MAV", "grab", "Grab"), ("GRAB *8ffadd66488c2f31", "grab", "GRAB"),
    ("AIRBNB * HM5AYXREAT", "airbnb", "AIRBNB"), ("eBay O*01-15057-15107", "ebay o", "eBay O"),
    ("FACEBK *AB1CD2EF42", "facebk", "FACEBK"), ("Grab* FOOD", "grab* food", "Grab* FOOD"),
    ("XDT*PT GLINTS PLATFOR", "xdt*pt glints platfor", "XDT*PT GLINTS PLATFOR"),
    ("PAYPAL *STEAM", "paypal *steam", "PAYPAL *STEAM"), ("PAYPAL *SHOP12345", "paypal *shop12345", "PAYPAL *SHOP12345"),
    ("Shop  One", "shop one", "Shop One")])
def test_only_an_order_number_leaves_the_name_of_the_seller(name, group, shown):
    assert (seller(name), seller_name(name)) == (group, shown)
    assert numbered(name) is (group in ("grab", "airbnb", "ebay o"))


def test_sellers_of_one_intermediary_are_different_groups():
    def group(name, **more):
        return account_group({"counterparty_raw": name, "amount": Decimal("-1"), "currency": "USD", "account_id": 1, "op_type": "card", **more})

    assert group("Grab* A-9HELMWSGWM9MAV") == group("Grab* A-9HUMO3PWX3RIAV") != group("Grab* A-9HUMO3PWX3RIAV", account_id=2)
    assert group("Shop One") != group("Shop One", op_type="statement")
    assert len({group(name) for name in ("PAYPAL *STEAM", "PAYPAL *SPOTIFY", "XDT*PT GLINTS", "XDT*OTHER 12")}) == 4
    assert recipient("Grab* A-9HELMWSGWM9MAV") != recipient("Grab* A-9HUMO3PWX3RIAV")  # правило владельца остаётся точным


@pytest.mark.asyncio
async def test_one_seller_takes_one_model_call_and_one_question(rules_db, clock):  # noqa: F811
    await _ride(rules_db, 1, 2, 3)
    ask, calls = _model(ASK, DONE)
    assert await _pass(clock, ask) == {"known_group": 2, "reviewed": 1} and len(calls) == 2
    assert await _open() == [("question", (1, 2, 3))]
    await _ride(rules_db, 4)
    await _pass(clock, ask)
    assert await _open() == [("question", (1, 2, 3, 4))] and len(calls) == 2
    await _stable(rules_db, clock, ask)


@pytest.mark.asyncio
async def test_open_single_questions_become_one(rules_db, clock):  # noqa: F811
    await _ride(rules_db, 1, 2, 3, 4, 5, 6)
    await _add(rules_db, 7, name="XDT*PT GLINTS")
    await _answer(rules_db, 1, "Поездка домой", clock.now)
    await _answer(rules_db, 2, "Ужин", clock.now)
    for ident in (3, 4, 7):
        await suggestions.ask_owner(ident, {"question": f"Операция №{ident}", "similar": {"tx_ids": [ident]}})
    for ident in (4, 5):
        await suggestions.suggest("explanation", str(ident), {"explanation": "tx", "similar": {"tx_ids": [ident]}}, tx_id=ident)
    ask, calls = _model(DONE)
    await _pass(clock, ask)
    assert ("question", (3, 4, 5, 6)) in await _open() and ("question", (7,)) in await _open() and len(await _open()) == 2
    closed = await sql(rules_db, "SELECT decided_by, count(*) FROM financier_suggestions WHERE status='rejected' GROUP BY 1")
    assert closed == [(REVISION, 4)] and await journal.refused_in([3, 4, 5, 6]) == set()
    told = await sql(rules_db, "SELECT explanation FROM fin_transactions WHERE id < 7 ORDER BY id")
    assert told == [("Поездка домой",), ("Ужин",), (None,), (None,), (None,), (None,)]
    assert await explain_owner_rules.rules() == []
    await _stable(rules_db, clock, ask)

    await _answer(rules_db, 3, "Другое", clock.now + HOUR / 2)  # ответили на одну: остальные всё ещё ждут
    await _pass(clock, ask)
    assert ("question", (4, 5, 6)) in await _open() and len(await _open()) == 2
    await _stable(rules_db, clock, ask)
    asked = next(row for row in await suggestions.open_list() if row["payload"].get("source") == "group")
    assert await suggestions.reject(asked["id"])  # об этих больше не спрашивают, о новой спросят
    await _pass(clock, ask)
    assert await _open() == [("question", (7,))]
    await _ride(rules_db, 8)
    await _pass(clock, ask)
    assert ("question", (8,)) in await _open() and len(await _open()) == 2


@pytest.mark.asyncio
async def test_a_single_common_answer_is_offered_to_the_rest(rules_db, clock):  # noqa: F811
    await _ride(rules_db, 1, 2, 3)
    ask, _ = _model(ASK, DONE)
    await _pass(clock, ask)
    await _answer(rules_db, 1, "Поездки", clock.now + HOUR / 2)
    await _pass(clock, ask)
    assert await _open() == [("explanation", (2, 3))]
    await _answer(rules_db, 2, "Ужин", clock.now + HOUR / 2)  # ответы разные, общего больше нет
    for _ in range(3):
        await _pass(clock, _model(ASK, DONE)[0])
    assert await _open() == [("question", (3,))]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [(EXPLAIN, ASK), (ASK, EXPLAIN)])
async def test_an_operation_never_has_both(rules_db, clock, order):  # noqa: F811
    await _add(rules_db, 1)
    await _pass(clock, _model(*order, DONE)[0])
    assert len(await _open()) == 1


@pytest.mark.asyncio
async def test_earlier_twins_leave_the_explanation(rules_db, clock):  # noqa: F811
    await _add(rules_db, 1)
    await _add(rules_db, 2, name="Shop Two")
    await suggestions.suggest("explanation", "1", {"explanation": "Еда"}, tx_id=1)
    await suggestions.suggest("explanation", "2", {"explanation": "План", "source": "plan_candidate"}, tx_id=2)
    for ident in (1, 2):
        await suggestions.ask_owner(ident, {"question": "Что это?"})
    await one_question.refresh(CTX.refs, "v", NOW)
    assert await _open() == [("explanation", (1,)), ("explanation", (2,))]


async def _explain(ident, *more):
    await suggestions.suggest("explanation", str(ident), {"explanation": "Еда", "similar": {"tx_ids": [ident, *more]}}, tx_id=ident)


async def _refuse(ident, *more):
    await suggestions.ask_owner(ident, {"question": "?", "similar": {"tx_ids": [ident, *more]}})
    asked, = (row for row in await suggestions.open_list() if (row["kind"], row["tx_id"]) == ("question", ident))
    assert await suggestions.reject(asked["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Shop One", RIDE])
async def test_a_refused_operation_never_returns(rules_db, clock, name):  # noqa: F811
    for ident in (1, 2, 3):
        await _add(rules_db, ident, name=name.format(ident))
    await _pass(clock, _model(DONE)[0])
    for row in await suggestions.open_list():  # об остальных после первого разбора спросил код
        assert await suggestions.reject(row["id"])
    await _refuse(1, 2, 3)
    await _explain(1)
    await _add(rules_db, 4, name=name.format(4))
    ask, _ = _model(DONE)
    await _pass(clock, ask)
    assert await _open() == [("explanation", (1,)), ("question", (4,))]
    await _stable(rules_db, clock, ask)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Shop One", RIDE])
async def test_explanations_of_refused_questions_stay(rules_db, clock, name):  # noqa: F811
    for ident in (1, 2):
        await _add(rules_db, ident, name=name.format(ident))
        await _refuse(ident)
        await _explain(ident)
    ask, _ = _model(DONE)
    await _pass(clock, ask)
    assert await _open() == [("explanation", (1,)), ("explanation", (2,))]
    await _stable(rules_db, clock, ask)


@pytest.mark.asyncio
@pytest.mark.parametrize("similar", [(), (2,)])
async def test_a_question_returns_once_after_its_explanation_is_refused(rules_db, clock, similar):  # noqa: F811
    for ident in (1, 2):
        await _add(rules_db, ident, name=f"Shop {'One' if similar else ident * 'I'}")
    ask, _ = _model(DONE)
    await _pass(clock, ask)
    await _explain(1, *similar)
    await suggestions.ask_owner(1, {"question": "?", "similar": {"tx_ids": [1, *similar]}})
    await _pass(clock, ask)
    assert await _open() == [("explanation", (1, *similar))]
    await _stable(rules_db, clock, ask)
    offer, = await suggestions.open_list()
    assert await suggestions.reject(offer["id"])
    await _pass(clock, ask)
    assert await _open() == [("question", (1, *similar))]
    await _stable(rules_db, clock, ask)
    asked, = await suggestions.open_list()
    assert await suggestions.reject(asked["id"])
    await _pass(clock, ask)
    assert await _open() == []
    await _stable(rules_db, clock, ask)


@pytest.mark.asyncio
async def test_a_question_that_cannot_be_asked_again_stays(rules_db):  # noqa: F811
    await _ride(rules_db, 1, 2)
    await suggestions.suggest("question", "other", {"question": "?", "similar": {"tx_ids": [1]}}, tx_id=1)
    await suggestions.suggest("question", "more", {"question": "?", "similar": {"tx_ids": [2]}}, tx_id=2)
    await sql(rules_db, "INSERT INTO financier_suggestions (kind, key, payload, status, decided_by, created_at)"
                        " SELECT 'question', id, '{}', 'rejected', 'owner', :now FROM fin_transactions", {"now": NOW})
    await one_question.refresh(CTX.refs, "v", NOW)
    assert await _open() == [("question", (1,)), ("question", (2,))]


WIDE = replace(CTX, refs={*CTX.refs, "mono:k2"})


async def _two_accounts(db, name="Shop One"):
    """Операции 1, 2 на своём счёте, 3 на втором, который может выпасть из личного контура."""
    for ident in (1, 2, 3):
        await _add(db, ident, name=name.format(ident))
    await sql(db, "UPDATE fin_transactions SET account_id=2 WHERE id=3")
    await suggestions.ask_owner(1, {"question": "?", "similar": {"tx_ids": [1, 3]}})


async def _rows(db):
    return await sql(db, "SELECT * FROM financier_suggestions ORDER BY id")


@pytest.mark.asyncio
@pytest.mark.parametrize("narrow", [CTX.refs, {"mono:k2"}])
async def test_a_hidden_operation_stays_when_its_neighbour_is_explained(rules_db, narrow):  # noqa: F811
    await _two_accounts(rules_db)
    await suggestions.suggest("explanation", "plan", {"explanation": "План", "source": "plan_candidate"}, tx_id=1)
    before = await _rows(rules_db)
    await one_question.refresh(narrow, "v", NOW)
    assert await _rows(rules_db) == before  # видны не все операции вопроса
    await one_question.refresh(WIDE.refs, "v", NOW)
    assert await _open() == [("explanation", (1,)), ("question", (3,))]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Shop One", RIDE])
async def test_a_merge_never_loses_an_operation_of_another_account(rules_db, name):  # noqa: F811
    await _two_accounts(rules_db, name)
    await suggestions.ask_owner(2, {"question": "?"})
    for refs in (CTX.refs, {"mono:k2"}, WIDE.refs, WIDE.refs):
        await one_question.refresh(refs, "v", NOW)
        assert await _open() == [("question", (1, 3)), ("question", (2,))]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Shop One", RIDE])
async def test_a_whole_account_out_of_sight_keeps_its_questions(rules_db, name):  # noqa: F811
    for ident in (1, 2):
        await _add(rules_db, ident, name=name.format(ident))
        await suggestions.ask_owner(ident, {"question": "?"})
    before = await _rows(rules_db)
    await one_question.refresh({"mono:k2"}, "v", NOW)
    assert await _rows(rules_db) == before
    await one_question.refresh(WIDE.refs, "v", NOW)
    assert await _open() == [("question", (1, 2))]


@pytest.mark.asyncio
async def test_a_pair_leaves_a_question_only_when_all_of_it_is_seen(rules_db):  # noqa: F811
    await _two_accounts(rules_db)
    await suggestions.ask_owner(1, {"question": "?", "similar": {"tx_ids": [1, 2, 3]}})
    await suggestions.suggest("explanation", "transfer:1:9", {"explanation": "Перевод", "tx_ids": [1, 9]}, tx_id=1)
    before = await _rows(rules_db)
    await pair_questions.refresh(CTX.refs, "v", NOW)
    assert await _rows(rules_db) == before
    await pair_questions.refresh(WIDE.refs, "v", NOW)
    assert await _open() == [("explanation", (1, 9)), ("question", (2, 3))]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "kind"), [("Shop One", "question"), ("Shop One", "explanation"), (RIDE, "question"),
                                            (RIDE, "explanation"), ("4441****1234", "question")])
async def test_a_new_operation_never_pushes_out_a_hidden_one(rules_db, clock, name, kind):  # noqa: F811
    ask, _ = _model(DONE)
    for ident in (1, 3):
        await _add(rules_db, ident, name=name.format(ident))
    await sql(rules_db, "UPDATE fin_transactions SET account_id=2 WHERE id=3")
    clock.now += HOUR
    await backlog.backlog_pass(WIDE, ask)
    await suggestions.suggest(kind, "1", {kind: "?", "source": "rule", "similar": {"tx_ids": [1, 3]}}, tx_id=1)
    await _add(rules_db, 2, name=name.format(2))
    for ctx in (CTX, CTX, WIDE, WIDE):  # счёт выпал, пришла новая операция, счёт вернулся
        clock.now += HOUR
        await backlog.backlog_pass(ctx, ask)
        assert await _open() == sorted([(kind, (1, 3)), ("question", (2,))])


def test_the_text_names_who_how_many_the_sum_and_the_period():
    def one(who, amount, day, currency="USD"):
        return Operation(who, None, Decimal(amount), currency, NOW.date().replace(month=day[1], day=day[0]))

    many = question([one(RIDE.format(i), "-1250.55", (i, i)) for i in (1, 2, 3)])
    assert many == ("Grab: 3 списания на 3 751,65 USD, с 1 января по 3 марта 2026. За что эти списания?"
                    " Если ответ общий, отметьте все и ответьте один раз.")
    assert question([one("Shop One", "-7", (5, 1))]) == "Shop One: списание на 7 USD, 5 января 2026. За что это?"
    assert question([one("Іван З.", "7", (5, 1))]).endswith("От кого и за что эти деньги?")
    assert question([one("4441****1234", "-7", (5, 1))]).startswith("Получатель не назван («4441****1234»)")
    assert question([Operation(None, "YouTube", Decimal("-7"), "USD", NOW.date())]).startswith("«YouTube»: списание")
    assert "21 списание" in question([one("Shop", "-1", (5, 1))] * 21) and "11 списаний" in question([one("Shop", "-1", (5, 1))] * 11)


def test_the_owner_sees_the_built_text_about_what_still_waits():
    def tx(ident, status):
        return {"id": ident, "at": "2026-01-05T20:00:00+00:00", "account": {}, "amount": "-7", "currency": "USD", "sign": "out",
                "counterparty": RIDE.format(ident), "description": None, "explanation": None, "status": status, "future": None}

    row = {"id": 1, "kind": "question", "key": "1", "tx_id": 1, "target_id": None,
           "payload": {"question": "Операция №1, confirmed=0", "similar": {"tx_ids": [1, 2]}}}
    shown = open_questions._view(row, {1: tx(1, "pending"), 2: tx(2, "explained")})
    assert shown["text"] == "Grab: списание на 7 USD, 6 января 2026. За что это?"
