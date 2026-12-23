"""Платёж, который назвал сам банк: одно предложение на группу, без модели и без вопроса. Данные выдуманы."""
import json
from datetime import timedelta
from pathlib import Path

import pytest
from dashboard.console.department import roles
from dashboard.console.financier import (
    backlog,
    backlog_queue,
    bank_offers,
    bank_rule,
    bank_texts,
    deps_ledger,
    engine_role,
    gate,
    passes,
    review,
    suggestions,
)
from financier_support import NOW, sql
from sqlalchemy.exc import DBAPIError
from test_financier_backlog import (  # noqa: F401 — фикстуры
    CTX,
    DONE,
    _add,
    _answer,
    _model,
    clock,
    queue,
)

pytestmark = pytest.mark.asyncio
LATE = "За просрочення по кредиту"
TAX = "ГУК у Зразковій обл/18050400"
BANK = "АТ «ЗРАЗОК БАНК»"
ASK = json.dumps({"tool": "owner.ask", "args": {"question": "Что это?"}})


async def _said(db, ident, text=LATE, name=None, amount="-7", **kwargs):
    await _add(db, ident, name=name, amount=amount, **kwargs)
    await sql(db, "UPDATE fin_transactions SET description=:d WHERE id=:i", {"d": text, "i": ident})


async def _open():
    return sorted(await suggestions.open_list(), key=lambda row: row["id"])


async def _reviewed_before(db, *idents, mark="d"):
    """Операции, которые прежняя версия разобрала без этого слоя."""
    for ident in idents:
        await sql(db, "INSERT INTO financier_seen (subject, fingerprint, attempts, outcome, updated_at)"
                      " VALUES (:s, :f, 0, 'done', :at)", {"s": f"tx:{ident}", "f": f"{mark}:old", "at": NOW})


async def _version():
    return gate.rules_version(await backlog.load_policy("personal", "finance"))


async def test_one_proposal_for_each_kind_and_no_model(queue):  # noqa: F811
    for ident in (1, 2, 3):
        await _said(queue, ident, amount=f"-{ident}")
    await _said(queue, 4, None, name=TAX)
    await _said(queue, 5, None, name=TAX)
    ask, calls = _model(ASK, DONE)
    assert (await backlog.dry_run(CTX, NOW))["outcome"] == {"bank_rule": 5} and not await _open()
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"bank_rule": 5} and state["left"] == 0 and not calls
    late, tax = await _open()
    assert (late["kind"], late["payload"]["explanation"]) == ("explanation", "Плата за просрочку по кредиту")
    assert late["payload"]["similar"]["tx_ids"] == [1, 2, 3] and late["payload"]["similar"]["count"] == 3
    assert (tax["payload"]["explanation"], tax["payload"]["similar"]["tx_ids"]) == ("Единый налог", [4, 5])
    assert "не указаны" in tax["payload"]["note"]
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and await _open() == [late, tax] and not calls
    await _said(queue, 6)
    await backlog.backlog_pass(CTX, ask)
    assert (await _open())[0]["payload"]["similar"]["tx_ids"] == [1, 2, 3, 6]
    assert await sql(queue, "SELECT count(*) FROM fin_explanations") == [(0,)]
    assert await sql(queue, "SELECT count(*) FROM fin_transactions WHERE status IS NOT NULL") == [(0,)]


async def test_reviewed_operations_return_once_and_the_rest_does_not(queue):  # noqa: F811
    await _said(queue, 1)
    await _said(queue, 2, "Кава")
    await _reviewed_before(queue, 1, 2, mark=f"m{await _version()}")
    await suggestions.ask_owner(1, {"question": "Что это?"})
    await suggestions.suggest("explanation", "1", {"explanation": "Догадка"}, tx_id=1)
    await suggestions.ask_owner(2, {"question": "Что это?"})
    assert (await backlog_queue.progress(CTX.refs, await _version(), NOW))["reasons"] == {"bank_rule": 1}
    ask, calls = _model(DONE)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"bank_rule": 1} and not calls
    assert [(r["kind"], r["tx_id"]) for r in await _open()] == [("question", 2), ("explanation", None)]
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and not calls


async def test_old_interest_and_breach_return_once_as_two_proposals(queue):  # noqa: F811
    texts = ("Списання відсотків за березень", "Списання відсотків за сiчень", "Списання відсотків Кредит До завтра на 14 днів",
             "Відповідальність за порушення грошового зобов’язання", "Штраф за порушення погашення заборгованості")
    for ident, text in enumerate(texts, start=1):
        await _said(queue, ident, text)
    await _said(queue, 6, "Переказ за березень", name="Shop")
    await _reviewed_before(queue, *range(1, 7), mark=f"m{await _version()}")
    await suggestions.ask_owner(2, {"question": "Что это?"})
    ask, calls = _model(DONE)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"bank_rule": 5}
    found = await _open()
    assert [(r["payload"]["rule"], r["payload"]["similar"]["tx_ids"]) for r in found] == [
        ("interest", [1, 2, 3]), ("breach", [4, 5])]
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and await _open() == found and not calls


async def test_a_shared_question_keeps_only_operations_the_bank_did_not_name(queue):  # noqa: F811
    await _said(queue, 1, name=BANK)
    await _said(queue, 2, "Інше", name=BANK)
    await _said(queue, 3, "Інше", name=BANK)
    await _reviewed_before(queue, 1, 2, 3, mark=f"m{await _version()}")
    await suggestions.ask_owner(1, {"question": "Что это?", "similar": {"count": 3, "tx_ids": [1, 2, 3]}})
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    asked, offer = await _open()
    assert (asked["kind"], asked["key"], asked["tx_id"]) == ("question", "2", 2)
    assert asked["payload"]["similar"]["tx_ids"] == [2, 3] and offer["payload"]["similar"]["tx_ids"] == [1]
    await backlog.backlog_pass(CTX, ask)
    assert await _open() == [asked, offer] and not calls


async def test_the_owner_rule_and_the_plan_are_stronger(queue):  # noqa: F811
    await _said(queue, 1)
    await _said(queue, 2)
    await sql(queue, "INSERT INTO fin_plan_items (id, tx_id) VALUES (1, 2)")  # операция уже закрыла платёж плана
    await sql(queue, "INSERT INTO fin_explain_rules (id, pattern, currency, created_at) VALUES"
                     " (1, 'просрочення', 'USD', '2026-01-01')")
    ask, _ = _model(DONE)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"explained": 2} and not await _open()
    await sql(queue, "UPDATE fin_explain_rules SET archived = 1")
    await sql(queue, "DELETE FROM financier_seen")
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"bank_rule": 1, "no_data": 1}
    offer, = await _open()
    assert offer["payload"]["similar"]["tx_ids"] == [1]
    await sql(queue, "UPDATE fin_explain_rules SET archived = 0")
    await backlog.backlog_pass(CTX, ask)
    assert await _open() == []  # правило владельца появилось позже предложения


async def test_a_planned_payment_is_reviewed_as_before(queue, monkeypatch):  # noqa: F811
    async def plan(refs, start, end):
        return [{"id": 5, "title": "Кредит", "direction": "i_owe", "due_on": "2026-01-05", "amount": 7, "currency": "USD"}]

    monkeypatch.setattr("dashboard.console.financier.deps_plan.open_plan", plan)
    await _said(queue, 1)
    ask, calls = _model(DONE)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"reviewed": 1} and len(calls) == 1
    assert sorted(r["kind"] for r in await _open()) == ["explanation", "plan_paid"]
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and len(calls) == 1


async def test_the_answer_of_the_owner_replaces_the_proposal(queue, clock):  # noqa: F811
    for ident in (1, 2):
        await _said(queue, ident, None, name=TAX)
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    await _answer(queue, 1, "Налог за сестру", NOW + timedelta(hours=1))
    clock.now = NOW + timedelta(hours=2)
    await backlog.backlog_pass(CTX, ask)
    offer, = await _open()
    assert offer["payload"]["source"] == "owner_answer" and offer["payload"]["similar"]["tx_ids"] == [2] and not calls


async def test_a_rejected_proposal_never_returns(queue, clock):  # noqa: F811
    for ident in (1, 2):
        await _said(queue, ident, None, name=TAX)
    ask, calls = _model(ASK, DONE)
    await backlog.backlog_pass(CTX, ask)
    assert await suggestions.reject((await _open())[0]["id"])
    clock.now = NOW + timedelta(hours=1)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"known_group": 1, "reviewed": 1} and len(calls) == 2
    asked, = await _open()
    assert asked["kind"] == "question" and asked["payload"]["similar"]["tx_ids"] == [1, 2]
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and await _open() == [asked]


async def _accept(db, ident):
    await sql(db, "UPDATE financier_suggestions SET status='accepted' WHERE id=:i", {"i": ident})


async def _stored(db):
    """Всё, что могла бы испортить недоступность источника: предложения с решениями и отметки разбора."""
    return [await sql(db, f"SELECT * FROM {table} ORDER BY 1") for table in ("financier_suggestions", "financier_seen")]


async def test_a_new_operation_after_an_accepted_proposal_gets_its_own(queue):  # noqa: F811
    await _said(queue, 1)
    await _said(queue, 2)
    await suggestions.suggest("explanation", "1", {"explanation": "Принятое"}, tx_id=1)
    await sql(queue, "UPDATE financier_suggestions SET status='accepted'")
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    first, = await _open()
    assert first["payload"]["similar"]["tx_ids"] == [2]
    await _accept(queue, first["id"])
    kept = await sql(queue, "SELECT * FROM financier_suggestions ORDER BY id")
    await _said(queue, 3)
    await suggestions.ask_owner(3, {"question": "Что это?"})
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"bank_rule": 1}
    second, = await _open()  # вопрос об операции 3 снят, потому что она видна в предложении
    assert (second["kind"], second["key"]) == ("explanation", f"{first['key']}#2")
    assert second["payload"]["similar"]["tx_ids"] == [3] and second["payload"]["rule"] == "late_loan"
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and await _open() == [second]
    await _said(queue, 4)
    await backlog.backlog_pass(CTX, ask)
    grown, = await _open()
    assert grown["id"] == second["id"] and grown["payload"]["similar"]["tx_ids"] == [3, 4]
    await _accept(queue, second["id"])
    await _said(queue, 5)
    await backlog.backlog_pass(CTX, ask)
    third, = await _open()
    assert third["key"] == f"{first['key']}#3" and third["payload"]["similar"]["tx_ids"] == [5]
    assert (await sql(queue, "SELECT * FROM financier_suggestions ORDER BY id"))[:2] == kept and not calls


async def test_after_a_rejection_new_operations_are_asked_about(queue):  # noqa: F811
    await _said(queue, 1, None, name=TAX)
    ask, calls = _model(ASK, DONE)
    await backlog.backlog_pass(CTX, ask)
    await _accept(queue, (await _open())[0]["id"])
    await _said(queue, 2, None, name=TAX)
    await backlog.backlog_pass(CTX, ask)
    offer, = await _open()
    assert offer["payload"]["similar"]["tx_ids"] == [2] and await suggestions.reject(offer["id"])
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"reviewed": 1} and len(calls) == 2
    asked, = await _open()  # принятая операция 1 не возвращается ни в очередь, ни в вопрос
    assert asked["kind"] == "question" and asked["payload"]["similar"]["tx_ids"] == [2]
    await _said(queue, 3, None, name=TAX)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"known_group": 1} and len(calls) == 2
    asked, = await _open()
    assert asked["kind"] == "question" and asked["payload"]["similar"]["tx_ids"] == [2, 3]


async def test_new_operations_after_two_refusals_get_their_own_question(queue):  # noqa: F811
    for ident in (1, 2):
        await _said(queue, ident, None, name=TAX)
    ask, calls = _model(ASK, DONE)
    await backlog.backlog_pass(CTX, ask)
    for kind in ("explanation", "question"):  # отказ от предложения банка, затем от вопроса
        row, = await _open()
        assert row["kind"] == kind and row["payload"]["similar"]["tx_ids"] == [1, 2] and await suggestions.reject(row["id"])
        await backlog.backlog_pass(CTX, ask)
    kept = await sql(queue, "SELECT * FROM financier_suggestions ORDER BY id")
    spent = len(calls)
    assert not await _open() and len(kept) == 2
    for ident, named in ((3, [3]), (4, [3, 4])):
        await _said(queue, ident, None, name=TAX)
        assert (await backlog.backlog_pass(CTX, ask))["result"] == {"known_group": 1}
        for _ in range(2):
            asked, = await _open()
            assert (asked["kind"], asked["key"], asked["payload"]["similar"]["tx_ids"]) == ("question", "3", named)
            assert (await backlog.backlog_pass(CTX, ask))["result"] == {}
    assert len(calls) == spent and (await sql(queue, "SELECT * FROM financier_suggestions ORDER BY id"))[:2] == kept
    assert await sql(queue, "SELECT count(*) FROM fin_transactions WHERE status IS NOT NULL") == [(0,)]


async def test_an_accepted_answer_covers_only_its_own_operations(queue, clock):  # noqa: F811
    for ident in (1, 2):
        await _said(queue, ident, None, name=TAX)
    await _answer(queue, 1, "Налог за сестру", NOW)
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    shared, = await _open()
    assert shared["payload"]["source"] == "owner_answer" and shared["payload"]["similar"]["tx_ids"] == [2]
    await _accept(queue, shared["id"])
    await _said(queue, 3, None, name=TAX)
    await backlog.backlog_pass(CTX, ask)
    offer, = await _open()
    assert offer["payload"]["source"] == "bank_rule" and offer["payload"]["similar"]["tx_ids"] == [3] and not calls


async def _before_an_outage(db):
    """Открытое предложение об операции 1, а операция 2 уже отмечена, но в предложение ещё не вошла."""
    await _said(db, 1)
    await backlog.backlog_pass(CTX)
    await _said(db, 2)
    await suggestions.ask_owner(2, {"question": "Что это?"})
    await suggestions.remember("bank:2", f"{bank_rule.VERSION}:offer", "done")
    return await _stored(db)


async def _after_an_outage(db):
    assert await bank_offers.refresh(CTX.refs) == 0
    offer, = await _open()
    assert offer["payload"]["similar"]["tx_ids"] == [1, 2]


@pytest.mark.parametrize("table", ["fin_transactions", "financier_seen", "financier_suggestions"])
async def test_a_missing_store_changes_nothing(queue, table):  # noqa: F811
    before = await _before_an_outage(queue)
    await sql(queue, f"ALTER TABLE {table} RENAME TO away")
    assert await bank_offers.refresh(CTX.refs) == 0
    await sql(queue, f"ALTER TABLE away RENAME TO {table}")
    assert await _stored(queue) == before
    await _after_an_outage(queue)


@pytest.mark.parametrize("table,column", [
    ("fin_accounts", "provider_ref"), ("financier_suggestions", "payload"), ("financier_seen", "fingerprint"),
    ("fin_explanations", "tx_id"), ("fin_explain_rules", "pattern"), ("fin_plan_items", "tx_id")])
async def test_a_failed_read_changes_nothing(queue, table, column):  # noqa: F811
    before = await _before_an_outage(queue)
    await sql(queue, f"ALTER TABLE {table} RENAME COLUMN {column} TO away")
    with pytest.raises(DBAPIError):
        await bank_offers.refresh(CTX.refs)
    await sql(queue, f"ALTER TABLE {table} RENAME COLUMN away TO {column}")
    assert await _stored(queue) == before
    await _after_an_outage(queue)


async def test_without_the_journal_of_proposals_nothing_is_marked(queue):  # noqa: F811
    await _said(queue, 1)
    tx, = await deps_ledger.transactions(CTX.refs, tx_id=1)
    await sql(queue, "ALTER TABLE financier_suggestions RENAME TO away")
    await review.review_tx(tx, CTX)
    assert await suggestions.seen("bank:1") is None
    await sql(queue, "ALTER TABLE away RENAME TO financier_suggestions")
    ask, calls = _model(DONE)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"bank_rule": 1} and not calls
    offer, = await _open()
    assert offer["payload"]["similar"]["tx_ids"] == [1]


@pytest.mark.parametrize("text,name,amount", [
    (LATE, "Shop", "-7"), (LATE, BANK, "7"), (None, "ГУК у Зразковій обл/22090100", "-7"),
    (None, "ТОВ Зразок/18050400", "-7"), ("Штраф за паркування", "Shop", "-7")])
async def test_anything_else_goes_the_usual_way(queue, text, name, amount):  # noqa: F811
    await _said(queue, 1, text, name=name, amount=amount)
    ask, calls = _model(DONE)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"reviewed": 1} and calls and not await _open()


async def test_the_daily_pass_proposes_without_the_model(queue):  # noqa: F811
    await _said(queue, 1, at="2026-12-19 09:00:00")
    ask, calls = _model(DONE)
    summary = await passes.daily_pass(CTX, ask)
    assert summary["suggested"] == 1 and summary["failed"] == 0 and not calls
    assert (await passes.daily_pass(CTX, ask))["suggested"] == 0 and len(await _open()) == 1


async def test_the_engine_ends_the_review_without_the_model(queue):  # noqa: F811
    await _said(queue, 1)
    done = await engine_role._prepare_operation({"data": {"payload": {"tx_id": 1, "backlog": True}}}, CTX)
    assert isinstance(done, roles.Done)
    await done.effect()
    assert (await suggestions.seen("tx:1"))["fingerprint"].startswith("d:")
    assert (await suggestions.seen("bank:1"))["fingerprint"] == f"{bank_rule.VERSION}:offer"


async def test_changed_phrases_return_recognised_operations_once(queue, monkeypatch):  # noqa: F811
    source = Path(bank_texts.__file__).read_text(encoding="utf-8")
    changed = bank_rule.version_of(source.replace("заборгованості", "боргу"))
    assert bank_rule.version_of(source) == bank_rule.VERSION != changed
    await _said(queue, 1)
    await _said(queue, 2, "Кава", name="Shop")
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    before, asked = await _open(), len(calls)
    monkeypatch.setattr(bank_rule, "VERSION", changed)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"bank_rule": 1}
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {}
    assert await _open() == before and len(calls) == asked


def _forget_the_phrases(monkeypatch, version="v-next"):
    """Новая версия фраз, которая не узнаёт ни одну прежнюю операцию."""
    monkeypatch.setattr(bank_rule, "VERSION", version)
    for module in (bank_rule, bank_offers):
        monkeypatch.setattr(module, "recognise", lambda tx: None)


async def _break(*_):
    raise RuntimeError("no connection")


async def test_an_operation_the_new_phrases_miss_is_asked_about_once(queue, monkeypatch):  # noqa: F811
    for ident in (1, 2):
        await _said(queue, ident, None, name=TAX)
    ask, calls = _model(ASK, DONE)
    await backlog.backlog_pass(CTX, ask)
    offer, = await _open()
    _forget_the_phrases(monkeypatch)
    assert await bank_rule.unreviewed(CTX.refs) == [1, 2]
    down, _ = _model(RuntimeError("model is down"))
    assert (await backlog.backlog_pass(CTX, down))["result"] == {"failed": 1, "wait": 1}
    assert await _open() == [offer]  # разбор не закончен: предложение остаётся
    with monkeypatch.context() as broken:
        broken.setattr(bank_offers, "refresh", _break)
        with pytest.raises(RuntimeError):
            await backlog.backlog_pass(CTX, ask)
    kept, asked = await _open()  # сбой между разбором и снятием: операции видны и там, и там
    assert kept == offer and asked["kind"] == "question" and asked["payload"]["similar"]["tx_ids"] == [1, 2]
    for _ in range(2):
        assert (await backlog.backlog_pass(CTX, ask))["result"] == {}
        assert await _open() == [asked] and len(calls) == 2


async def test_an_interrupted_mark_is_finished_by_the_next_pass(queue, monkeypatch):  # noqa: F811
    await _said(queue, 1, None, name=TAX)
    ask, calls = _model(ASK, DONE)
    await backlog.backlog_pass(CTX, ask)
    offer, = await _open()
    _forget_the_phrases(monkeypatch)
    with monkeypatch.context() as broken:
        broken.setattr(bank_rule, "remember", _break)
        assert (await backlog.backlog_pass(CTX, ask))["result"] == {"failed": 1}
    kept, asked = await _open()
    assert kept == offer and asked["kind"] == "question"
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"unchanged": 1}
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {}
    assert await _open() == [asked] and len(calls) == 2


async def test_an_offer_keeps_only_operations_still_waiting_for_review(queue, monkeypatch):  # noqa: F811
    await _said(queue, 1)
    await _said(queue, 2)
    await backlog.backlog_pass(CTX)
    offer, = await _open()
    _forget_the_phrases(monkeypatch)
    await suggestions.remember("bank:1", "v-next:other", "done")
    assert await bank_offers.refresh(CTX.refs) == 0
    left, = await _open()
    assert left["id"] == offer["id"] and left["payload"]["explanation"] == offer["payload"]["explanation"]
    assert left["payload"]["similar"]["tx_ids"] == [2]


async def test_new_phrases_leave_an_accepted_offer_alone(queue, monkeypatch):  # noqa: F811
    await _said(queue, 1)
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    await _accept(queue, (await _open())[0]["id"])
    kept, = await sql(queue, "SELECT * FROM financier_suggestions")
    await _said(queue, 2)
    await backlog.backlog_pass(CTX, ask)
    monkeypatch.setattr(bank_rule, "VERSION", "v-next")
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"bank_rule": 1}
    _forget_the_phrases(monkeypatch, "v-last")
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"no_data": 1} and (state["unknown"], state["left"]) == (2, 0)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and not calls
    assert kept in await sql(queue, "SELECT * FROM financier_suggestions")
    asked, = await _open()  # банк операцию больше не называет: о ней один вопрос по тексту
    assert (asked["kind"], asked["payload"]["similar"]["tx_ids"]) == ("question", [2])
