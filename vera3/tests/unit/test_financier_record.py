"""Финансист записывает вид операции сам (`tx.record`), запись отменяется; сбой разбор не останавливает. Данные выдуманные."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from dashboard.console.department import store
from dashboard.console.financier import (
    engine_role,
    flag,
    gate,
    owner_queue,
    review_memory,
    service,
    suggestions,
)
from dashboard.console.studio_team import state as st
from financier_support import sql
from test_financier_auto_rules import auto_db  # noqa: F401 — фикстура
from test_financier_backlog import (  # noqa: F401 — фикстура clock
    DONE,
    _model,
    _run,
    clock,
)
from test_financier_by_code import CTX, _op, code_db  # noqa: F401 — фикстура
from test_financier_owner_rules import rules_db  # noqa: F401 — фикстура
from vera_shared import flags
from vera_shared.finance import auto_journal, explain_view

pytestmark = pytest.mark.asyncio
TAIL = "конец-описания-банка"
LONG = " ".join(["Оплата заказа в кофейне на углу"] * 40) + f" {TAIL}"


def _record(**args):
    return json.dumps({"tool": "tx.record", "args": args})


async def test_model_reads_the_whole_bank_text_and_records_the_kind_which_the_owner_undoes(code_db, clock):  # noqa: F811
    await _op(code_db, 1, "-12", name="Coffee Lab")
    await sql(code_db, "UPDATE fin_transactions SET description = :d WHERE id = 1", {"d": LONG})
    model, calls = _model(_record(kind="expense", category="Еда и кафе"), DONE)
    await _run(CTX, model)
    event = calls[0][-1]["content"]
    assert len(LONG) > 1000 and TAIL in event and "own_accounts" in event
    assert "tx.record" in calls[0][0]["content"] and "максимум" not in calls[0][0]["content"]
    written = await explain_view.explanation_of(1)
    assert (written["explained_by"], written["rule"], written["explanation"]) == ("agent", "agent:expense", "Еда и кафе")
    assert [(row["action"], row["rule"]) for row in await auto_journal.entries(CTX.refs)] == [("applied", "agent:expense")]
    assert await sql(code_db, "SELECT count(*) FROM fin_explain_rules") == [(0,)]
    assert [row["kind"] for row in await suggestions.open_list()] == []

    clock.now += timedelta(hours=1)
    undone = await auto_journal.undo(1)
    assert undone["rule"] == "agent:expense" and await explain_view.explanation_of(1) is None
    assert [row["action"] for row in await auto_journal.entries(CTX.refs)] == ["undone", "applied"]
    clock.now += timedelta(hours=1)
    asked = len(calls)
    await _run(CTX, model)  # после отмены Финансист сам в эту операцию не пишет: о ней спрашивает код
    assert await explain_view.explanation_of(1) is None and len(calls) == asked
    assert await suggestions.open_list() == []  # вопрос не строка: операция сама стоит в очереди владельца
    assert [item["id"] for item in await owner_queue._items(CTX.refs)] == ["tx:1"]


async def test_a_transfer_between_own_accounts_and_an_income_are_kinds_too(code_db, clock):  # noqa: F811
    await _op(code_db, 1, "250", name="Studio North")
    model, _calls = _model(_record(kind="expense", category="Еда"), _record(kind="income", category="", remember=True), DONE)  # «запомнить» у модели нет
    await _run(CTX, model)  # расход с плюсом модель записать не может, доход — может
    written = await explain_view.explanation_of(1)
    assert (written["rule"], written["explanation"]) == ("agent:income", "Доход")
    # Правила даёт только владелец своим ответом: запись модели их не прибавляет, что бы она ни прислала.
    assert await sql(code_db, "SELECT count(*) FROM fin_explain_rules") == [(0,)]
    await _op(code_db, 2, "-300", name="Deposit Desk")
    model, _calls = _model(_record(kind="transfer"), DONE)
    await _run(CTX, model)
    assert (await explain_view.explanation_of(2))["rule"] == "agent:transfer"


async def test_an_operation_is_still_asked_about_after_twenty_failures(code_db, clock):  # noqa: F811
    await _op(code_db, 1, "-12", name="Coffee Lab")
    model, calls = _model(*["не JSON"] * 20, _record(kind="expense", category="Еда и кафе"), DONE)
    engine = await gate.engine(CTX.refs, backlog=True)
    with pytest.raises(gate.Deferred):
        await engine_role.review.review_tx(await engine_role._operation(CTX, 1), CTX, engine)
    for _ in range(20):
        await model.work(retry=True)
    row, = await store.rows()
    assert len(calls) == 20 and row["state"] in st.ACTIVE and row["failures"] == 20
    assert "Прошлый ответ не принят" in calls[-1][-1]["content"]
    await model.work(retry=True)
    assert (await store.rows())[0]["state"] == "done" and (await explain_view.explanation_of(1))["explained_by"] == "agent"
    assert (await review_memory.seen("tx:1"))["outcome"] == "done"


async def test_twenty_failed_reviews_only_lengthen_the_pause(code_db, clock):  # noqa: F811
    await _op(code_db, 1, "-12", name="Coffee Lab")
    for _ in range(20):
        await review_memory.remember("tx:1", "x", "error")
    memory = await review_memory.seen("tx:1")
    assert memory["attempts"] == 20 and not review_memory.settled(memory, "x")
    assert review_memory.failing(memory, clock.now + timedelta(minutes=29))
    assert not review_memory.failing(memory, clock.now + timedelta(minutes=31))
    assert (await _run(CTX))["reasons"] == {"retry_later": 1}
    clock.now += timedelta(minutes=31)
    assert (await _run(CTX))["result"] != {} and (await review_memory.seen("tx:1"))["outcome"] == "done"


async def test_with_no_switches_set_the_engine_is_the_path(code_db, clock, monkeypatch):  # noqa: F811
    for name in ("FINANCIER", "FINANCIER_BACKLOG"):
        monkeypatch.delenv(name, raising=False)
    assert flag.enabled() and flag.backlog_enabled() and engine_role.ROLE.enabled()
    assert "FINANCIER_ENGINE" not in {one.name for one in flags.FLAGS}
    assert not hasattr(service, "loop") and engine_role.ROLE.intake is engine_role.intake
    await _op(code_db, 1, "-12", name="Coffee Lab")
    monkeypatch.setattr(service.schema, "_checked", True)
    _model(DONE)
    assert "daily" in await service.cycle(datetime.now(UTC))
    assert [(row["agent"], row["kind"]) for row in await store.rows()] == [("finance", "transaction")]



async def test_statement_evidence_records_each_operation_without_changing_the_ledger(code_db, clock):  # noqa: F811
    """Scripted model replies exercise the operation path; live model acceptance follows release."""
    cases = [
        (1, "-13.40", 1, "Monthly account maintenance charge, December", "expense", "Обслуживание счёта"),
        (2, "-29.60", 2, "Charge for failure to fulfil monetary obligation, December", "expense", "Плата за нарушение обязательства"),
        (3, "-7.30", 1, "Monthly borrowing cost: interest on outstanding credit", "expense", "Проценты по кредиту"),
        (4, "2.10", 2, "Savings deposit interest credited for December", "income", "Проценты по вкладу"),
    ]
    for ident, amount, account, description, kind, category in cases:
        await _op(code_db, ident, amount, account=account, name="Example Bank")
        await sql(code_db, "UPDATE fin_transactions SET description=:d WHERE id=:i", {"d": description, "i": ident})
        model, calls = _model(_record(kind=kind, category=category), DONE)
        await _run(CTX, model)
        assert len(calls) == 2, "назначение вне словаря bank_texts должно попасть к агенту"
        content = calls[0][-1]["content"]
        event = json.loads(content[content.index("{"):])
        tx = event["transaction"]
        assert (tx["id"], Decimal(str(tx["amount"])), tx["account_id"], tx["description"]) == (ident, Decimal(amount), account, description)
        assert event["candidate_plan_item"] is None and not event["transaction"]["receipt"]
        written = await explain_view.explanation_of(ident)
        assert (written["rule"], written["explanation"], written["linked_tx_id"]) == (f"agent:{kind}", category, None)
        before = len(calls)
        await _run(CTX, model)
        assert len(calls) == before
    rows = await sql(code_db, "SELECT id, amount, account_id, description FROM fin_transactions ORDER BY id")
    assert [(r[0], Decimal(str(r[1])), r[2], r[3]) for r in rows] == [
        (ident, Decimal(amount), account, description) for ident, amount, account, description, _, _ in cases]
    assert await sql(code_db, "SELECT count(*) FROM fin_explanations") == [(4,)]
    assert await sql(code_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]
    assert await sql(code_db, "SELECT count(*) FROM fin_explain_rules") == [(0,)]
    assert await owner_queue._items(CTX.refs) == []
    assert await suggestions.open_list() == []


async def test_ambiguous_statement_still_allows_the_owner_question(code_db, clock):  # noqa: F811
    await _op(code_db, 1, "-18", name="Example Bank")
    await sql(code_db, "UPDATE fin_transactions SET description='Adjustment' WHERE id=1")
    question = json.dumps({"tool": "owner.ask", "args": {"question": "Каково назначение корректировки?"}})
    model, calls = _model(question, DONE)
    await _run(CTX, model)
    assert len(calls) == 2 and await explain_view.explanation_of(1) is None
    assert [item["id"] for item in await owner_queue._items(CTX.refs)] == ["tx:1"]
    await _run(CTX, model)
    assert len(calls) == 2
