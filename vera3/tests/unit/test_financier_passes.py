"""F8: дневной разбор и ночной пересчёт только предлагают — денежных фактов не пишут, повтор и отказ не дублируют.

Здесь то, что делает код прохода; ответы модели и роль движка — в `test_financier_engine.py`."""
import json

import pytest
from dashboard.console.department import roles, store
from dashboard.console.financier import (
    agent,
    engine_role,
    gate,
    passes,
    review,
    review_assess,
    review_memory,
    runs,
    suggestions,
    tools,
)
from dashboard.console.financier.gate import Engine
from dashboard.console.financier.tools import Ctx
from financier_support import (
    F5_DDL,
    NOW,
    PLAN_DDL,
    PLAN_ITEM,
    REFS,
    TODAY,
    FakeF7,
    Rule,
    create_tables,
    ddl,
    fake_f5,
    install,
    seed_ledger,
    sql,
)

pytestmark = pytest.mark.asyncio
CTX = Ctx(REFS, TODAY)


@pytest.fixture(autouse=True)
def pass_clock(monkeypatch):
    monkeypatch.setattr(passes, "utc_naive_now", lambda: NOW)


@pytest.fixture
def role(monkeypatch):
    """Роль движка записана, сам движок не идёт: отданные модели разборы остаются в очереди."""
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(engine_role.ROLE)


async def _sim(db, monkeypatch, rules=None):
    await seed_ledger(db)
    await ddl(db, PLAN_DDL + F5_DDL)
    await create_tables()
    f7 = FakeF7(feed=[PLAN_ITEM])
    install(monkeypatch, f7, fake_f5(rules or []))
    return f7


async def _kinds(db):
    return sorted((r[0], r[1]) for r in await sql(db, "SELECT kind, tx_id FROM financier_suggestions"))


async def test_daily_sim_income_is_suggested_not_written(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch, [Rule(3, "netflix", "Подписка")])
    first = await passes.daily_pass(CTX)
    assert first["status"] == "ok" and first["cursor"] == 2 and first["suggested"] == 4 and first["unknown"] == 1
    # приход SIM: платёж плана, чек и объяснение — предложения; Netflix объяснён правилом владельца — только чек
    assert await _kinds(sqlite_db) == [("event_link", 1), ("event_link", 2), ("explanation", 1), ("plan_paid", 1)]
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]  # связи не пишутся
    assert await runs.last_value("daily", "cursor") == 2
    again = await passes.daily_pass(CTX)
    assert again["reviewed"] == 0 and again["cursor"] == 2 and len(await _kinds(sqlite_db)) == 4


async def test_owner_rejection_is_never_recreated(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    tx = (await passes.deps_ledger.transactions(REFS, tx_id=1))[0]
    await review.review_tx(tx, CTX)
    plan = next(r for r in await suggestions.open_list() if r["kind"] == "plan_paid")
    assert await suggestions.reject(plan["id"])
    await sql(sqlite_db, "DELETE FROM financier_seen")  # даже если разбор пойдёт заново
    assert (await review.review_tx(tx, CTX))["suggested"] == 0
    assert [r["kind"] for r in await suggestions.open_list()].count("plan_paid") == 0


async def test_failing_operation_holds_cursor_while_it_fails(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    real, broken = review.review_tx, [True]

    async def flaky(tx, ctx, engine=None):
        if tx["id"] == 1 and broken:
            raise RuntimeError("boom")
        return await real(tx, ctx, engine)

    monkeypatch.setattr(passes, "review_tx", flaky)
    for attempt in range(1, 6):  # предела попыток нет: курсор стоит, пока операция не разобрана
        summary = await passes.daily_pass(CTX)
        assert (summary["cursor"], summary["failed"], summary["status"]) == (0, 1, "partial")
        assert (await review_memory.seen("tx:1"))["attempts"] == attempt
    broken.clear()
    assert (await passes.daily_pass(CTX))["cursor"] == 2


async def test_review_waiting_for_the_model_leaves_the_item_pending(sqlite_db, monkeypatch, role):
    await _sim(sqlite_db, monkeypatch, [Rule(3, "netflix", "Подписка")])
    await sql(sqlite_db, "INSERT INTO inbox_items (id, source_kind, source_ref, status, reaction, tx_id, steps)"
                         " VALUES (5, 'transaction', 'tx:1', 'decided', 'to_finance', 1, '[]')")
    for _ in range(2):
        first = await passes.daily_pass(CTX, Engine())
        assert (first["status"], first["cursor"], first["inbox"], first["pending"]) == ("partial", 0, 0, 1)
        assert first["failed"] == 0 and await review_memory.seen("inbox:5") is None  # ожидание модели — не сбой
        assert await gate.waiting(backlog=False) == {1} and len(await store.rows()) == 1
    assert await review_memory.seen("tx:1") is None
    assert (await review_memory.seen("tx:2"))["fingerprint"].startswith("d:")  # правило владельца: модель не нужна


async def test_failed_review_after_new_evidence_keeps_the_earlier_review(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    tx, = await passes.deps_ledger.transactions(REFS, tx_id=1)
    assert await passes._review(tx, CTX, None) is not None
    verified = await review_memory.seen("tx:1")
    await sql(sqlite_db, "UPDATE fin_transactions SET description='New evidence' WHERE id=1")
    tx, = await passes.deps_ledger.transactions(REFS, tx_id=1)
    real = review_assess.assess

    async def broken(*_args):
        raise RuntimeError("fixture")

    monkeypatch.setattr(review_assess, "assess", broken)
    assert await passes._review(tx, CTX, None) is None
    assert await review_memory.seen("tx:1") == verified
    assert (await review_memory.seen("retry:tx:1"))["outcome"] == "error"
    monkeypatch.setattr(review_assess, "assess", real)
    assert await passes._review(tx, CTX, None) is not None
    assert (await review_memory.seen("tx:1"))["fingerprint"] != verified["fingerprint"]
    assert (await review_memory.seen("retry:tx:1"))["attempts"] == 0


async def test_inbox_items_once_and_inbox_not_written(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    await sql(sqlite_db, "INSERT INTO inbox_items (id, source_kind, source_ref, status, reaction, tx_id, summary, steps)"
                         " VALUES (5, 'transaction', 'tx:1', 'decided', 'to_finance', 1, 'SIM', '[]'),"
                         " (6, 'transaction', 'tx:9', 'decided', 'to_finance', 9, 'чужая', '[]')")
    first = await passes.daily_pass(CTX)
    assert first["inbox"] == 1 and first["inbox_cursor"] == 5
    assert await review_memory.seen("inbox:6") is None
    assert (await passes.daily_pass(CTX))["inbox"] == 0
    assert await sql(sqlite_db, "SELECT status, reason FROM inbox_items WHERE id = 5") == [("decided", None)]


async def test_inbox_retries_restored_transaction_below_cursor(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    await sql(sqlite_db, "INSERT INTO inbox_items (id, source_kind, source_ref, status, reaction, tx_id, steps)"
                         " VALUES (1, 'transaction', 'tx:1', 'new', NULL, 1, '[]'),"
                         " (6, 'transaction', 'tx:2', 'decided', 'to_finance', 2, '[]')")
    assert (await passes.daily_pass(CTX))["inbox_cursor"] == 6
    baseline = await _kinds(sqlite_db)
    await sql(sqlite_db, "UPDATE inbox_items SET status='decided', reaction='to_finance' WHERE id=1")

    real = review.review_tx
    attempts = []

    async def flaky(tx, ctx, engine=None):
        attempts.append(tx["id"])
        if len(attempts) == 1:
            raise RuntimeError("fixture")
        return await real(tx, ctx, engine)

    monkeypatch.setattr(passes, "review_tx", flaky)
    failed = await passes.daily_pass(CTX)
    assert failed["inbox"] == 0 and failed["inbox_cursor"] == 6
    assert failed["status"] == "partial" and failed["failed"] == 1
    assert (await review_memory.seen("inbox:1"))["outcome"] == "error"
    retried = await passes.daily_pass(CTX)
    assert retried["inbox"] == 1 and retried["inbox_cursor"] == 6
    assert (await review_memory.seen("inbox:1"))["outcome"] == "done"
    assert (await passes.daily_pass(CTX))["inbox"] == 0
    assert attempts == [1, 1] and await _kinds(sqlite_db) == baseline


async def test_nightly_rebuilds_plan_and_leaves_summary(sqlite_db, monkeypatch):
    f7 = await _sim(sqlite_db, monkeypatch, [Rule(3, "netflix", "Подписка")])
    summary = await passes.nightly_pass(CTX)
    assert ("rebuild", 9) in f7.calls
    assert summary["created"] == 2 and summary["rebuilt"] == 1 and summary["unknown"] == 1
    assert summary["open_suggestions"] == 4 and summary["text"].startswith("Сутки: операций 2, предложено 4")
    last = (await runs.recent("nightly", 1))[0]
    assert last["status"] == "ok" and last["summary"]["created"] == 2
    assert last["summary"]["forecast_30d"]["net_usd"] == "500"


async def test_vera_month_matches_use_exact_scope_and_never_propose_links(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","finance"]]')
    await sql(sqlite_db, "UPDATE event_money SET occurred_at = '2026-12-01 09:00:00' WHERE event_id = 77")
    await sql(sqlite_db, "UPDATE events SET source = 'gmail', account = 'finance' WHERE id = 77")
    await sql(sqlite_db, "INSERT INTO events (id, triage_status, source, account, project) VALUES"
                         " (80, 'done', 'gmail', 'other', 'personal'), (81, 'done', 'gmail', 'finance', 'other'),"
                         " (82, 'done', 'gmail', 'finance', 'personal')")
    await sql(sqlite_db, "INSERT INTO event_money"
                         " SELECT id, event_id, 500, 'USD', '2026-12-01 09:00:00', 'text', 'PRIVATE_VERA_TEXT'"
                         " FROM (SELECT 9 AS id, 77 AS event_id UNION ALL SELECT 10, 80 UNION ALL SELECT 11, 81"
                         " UNION ALL SELECT 12, 82) AS fixtures")
    tx, = await passes.deps_ledger.transactions(REFS, tx_id=1)
    found = await review_assess.assess(tx, CTX)
    event = tools.plain(review.model_event(tx, found, None, []))  # так событие хранит роль движка
    assert "PRIVATE_VERA_TEXT" not in json.dumps(event, default=str)  # несвязанные события модели не уходят
    assert event["vera_reconciliation"] == {
        "status": "ambiguous", "window": "calendar_month", "from": "2026-12-01", "through": "2026-12-31",
        "matches": 2, "confirmed": 0,
    }
    await review.review_tx(tx, CTX)
    assert ("event_link", 1) not in await _kinds(sqlite_db)


async def test_unknown_operations_go_to_the_role_once_and_only_suggestion_tools(sqlite_db, monkeypatch, role):
    await _sim(sqlite_db, monkeypatch)
    await passes.daily_pass(CTX)
    assert await store.rows() == []  # без движка проход модель не зовёт
    await sql(sqlite_db, "DELETE FROM financier_runs")
    await sql(sqlite_db, "DELETE FROM financier_seen")
    on = await passes.daily_pass(CTX, Engine())
    assert (on["pending"], on["failed"], on["reviewed"], on["cursor"]) == (2, 0, 0, 0)
    sent = sorted(await store.rows(), key=lambda r: r["data"]["payload"]["tx_id"])  # записаны в один момент
    assert [(r["kind"], r["data"]["payload"]) for r in sent] == [
        ("transaction", {"tx_id": n, "backlog": False}) for n in (1, 2)]
    assert await gate.waiting(backlog=False) == {1, 2} and await gate.waiting(backlog=True) == set()
    await passes.daily_pass(CTX, Engine())  # тот же вход — второго события нет
    assert len(await store.rows()) == 2
    system = agent.build_messages({})[0]["content"]
    assert "suggest.explanation" in system and "tx.record" in system and "plan.mark_paid" not in system
    assert "максимум" not in system
    assert await tools.call("plan.mark_paid", {"item_id": 31, "tx_id": 2}, CTX) == {"error": "UnknownTool"}


async def test_daily_ignores_history_loaded_after_cursor(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    assert (await passes.daily_pass(CTX))["cursor"] == 2
    await sql(sqlite_db, "INSERT INTO fin_transactions VALUES (10, 1, 'card', '2022-01-01 00:00:00',"
                         " '2022-01-01', 10, 'USD', 'backfill', NULL)")
    assert (await passes.daily_pass(CTX))["reviewed"] == 0
    assert await review_memory.seen("tx:10") is None
