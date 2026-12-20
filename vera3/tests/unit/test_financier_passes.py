"""F8: дневной разбор и ночной пересчёт только предлагают — денежных фактов не пишут, повтор и отказ не дублируют."""
import itertools
import json

import pytest
from dashboard.console.financier import agent, passes, review, runs, suggestions
from dashboard.console.financier.deps import Unavailable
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
    drop,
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


async def test_failing_operation_holds_cursor_until_attempts_run_out(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    real = review.review_tx

    async def flaky(tx, ctx, ask=None):
        if tx["id"] == 1:
            raise RuntimeError("boom")
        return await real(tx, ctx, ask)

    monkeypatch.setattr(passes, "review_tx", flaky)
    for _ in range(suggestions.MAX_ATTEMPTS - 1):
        summary = await passes.daily_pass(CTX)
        assert summary["cursor"] == 0 and summary["failed"] == 1
    assert (await passes.daily_pass(CTX))["cursor"] == 2  # после MAX_ATTEMPTS курсор идёт дальше


async def test_bad_model_reply_leaves_the_item_pending_and_can_be_retried(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch, [Rule(3, "netflix", "Подписка")])
    monkeypatch.setenv("FINANCIER", "on")
    await sql(sqlite_db, "INSERT INTO inbox_items (id, source_kind, source_ref, status, reaction, tx_id, steps)"
                         " VALUES (5, 'transaction', 'tx:1', 'decided', 'to_finance', 1, '[]')")
    replies = iter(("malformed", '{"done":{}}', '{"done":{"summary":"reviewed"}}'))

    async def ask(_messages):
        return next(replies), {"model": "fixture"}

    first = await passes.daily_pass(CTX, ask)
    assert (first["status"], first["cursor"], first["inbox"]) == ("partial", 0, 0)
    assert (await suggestions.seen("inbox:5"))["outcome"] == "error"
    empty = await passes.daily_pass(CTX, ask)
    assert (empty["status"], empty["cursor"], empty["inbox"]) == ("partial", 0, 0)
    assert (await suggestions.seen("inbox:5"))["attempts"] == 2
    second = await passes.daily_pass(CTX, ask)
    assert (second["status"], second["cursor"], second["inbox"]) == ("ok", 2, 1)
    assert (await suggestions.seen("inbox:5"))["outcome"] == "done"

    # A failed review after new evidence must not erase the earlier valid review.
    verified = await suggestions.seen("tx:1")
    await sql(sqlite_db, "UPDATE fin_transactions SET description='New evidence' WHERE id=1")
    tx, = await passes.deps_ledger.transactions(REFS, tx_id=1)
    replies = iter(("malformed", '{"done":{"summary":"reviewed with fresh evidence"}}'))
    assert await passes._review(tx, CTX, ask) is None
    assert await suggestions.seen("tx:1") == verified
    assert (await suggestions.seen("retry:tx:1"))["outcome"] == "error"
    assert await passes._review(tx, CTX, ask) is not None
    assert (await suggestions.seen("tx:1"))["fingerprint"] != verified["fingerprint"]
    assert (await suggestions.seen("retry:tx:1"))["attempts"] == 0


async def test_inbox_items_once_and_inbox_not_written(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    await sql(sqlite_db, "INSERT INTO inbox_items (id, source_kind, source_ref, status, reaction, tx_id, summary, steps)"
                         " VALUES (5, 'transaction', 'tx:1', 'decided', 'to_finance', 1, 'SIM', '[]'),"
                         " (6, 'transaction', 'tx:9', 'decided', 'to_finance', 9, 'чужая', '[]')")
    first = await passes.daily_pass(CTX)
    assert first["inbox"] == 1 and first["inbox_cursor"] == 5
    assert await suggestions.seen("inbox:6") is None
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

    async def flaky(tx, ctx, ask=None):
        attempts.append(tx["id"])
        if len(attempts) == 1:
            raise RuntimeError("fixture")
        return await real(tx, ctx, ask)

    monkeypatch.setattr(passes, "review_tx", flaky)
    failed = await passes.daily_pass(CTX)
    assert failed["inbox"] == 0 and failed["inbox_cursor"] == 6
    assert failed["status"] == "partial" and failed["failed"] == 1
    assert (await suggestions.seen("inbox:1"))["outcome"] == "error"
    retried = await passes.daily_pass(CTX)
    assert retried["inbox"] == 1 and retried["inbox_cursor"] == 6
    assert (await suggestions.seen("inbox:1"))["outcome"] == "done"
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


async def test_missing_dependencies_make_partial_run_not_failure(sqlite_db, monkeypatch):
    await create_tables()
    await drop(sqlite_db, "fin_transactions", "fin_plan_items")
    install(monkeypatch)
    daily = await passes.daily_pass(CTX)
    nightly = await passes.nightly_pass(CTX)
    assert daily["status"] == nightly["status"] == "partial"
    assert set(nightly["missing"]) == {"F1", "F7"}
    assert nightly["net_usd_30d"] is None


async def test_runs_without_journal_are_unavailable(sqlite_db):
    assert isinstance(await runs.record("daily", TODAY, TODAY, "ok", {}), Unavailable)
    assert isinstance(await runs.recent(), Unavailable)
    assert await runs.last_value("daily", "cursor") == 0


async def test_model_once_per_input_and_only_suggestion_tools(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    replies = itertools.cycle([
        {"tool": "tx.get", "args": {}},
        {"tool": "plan.mark_paid", "args": {"item_id": 31, "tx_id": 2}},
        {"tool": "suggest.explanation", "args": {"explanation": "Подписка Netflix", "confidence": 0.9}},
        {"done": {"summary": "предложено", "sources": ["tx.get"]}},
    ])
    seen = []

    async def ask(messages):
        seen.append(messages)
        return json.dumps(next(replies)), {"model": "test-model"}

    monkeypatch.setenv("FINANCIER", "off")
    await passes.daily_pass(CTX, ask)
    assert not seen  # выключено — модель не зовётся
    monkeypatch.setenv("FINANCIER", "on")
    await sql(sqlite_db, "DELETE FROM financier_runs")
    await sql(sqlite_db, "DELETE FROM financier_seen")
    on = await passes.daily_pass(CTX, ask)
    assert seen[0][0]["role"] == "system" and "suggest.explanation" in seen[0][0]["content"]
    assert "plan.mark_paid" not in seen[0][0]["content"]
    assert '"UnknownTool"' in seen[2][-1]["content"]
    assert ("explanation", 2) in await _kinds(sqlite_db) and on["suggested"] == 2 and on["failed"] == 0
    assert (await runs.recent("daily", 1))[0]["model"] == "test-model"
    await sql(sqlite_db, "DELETE FROM financier_runs")
    calls = len(seen)
    await passes.daily_pass(CTX, ask)  # тот же вход — модель второй раз не зовётся
    assert len(seen) == calls


async def test_agent_stops_on_bad_reply_and_step_limit(monkeypatch):
    monkeypatch.setenv("FINANCIER", "on")

    async def garbage(messages):
        return "не json", {}

    assert (await agent.run({}, CTX, garbage)).outcome == "bad_reply"

    async def loops(messages):
        return json.dumps({"tool": "tx.get", "args": {}}), {}

    result = await agent.run({}, CTX, loops)
    assert result.outcome == "steps_exhausted" and len(result.calls) == agent.MAX_STEPS


async def test_daily_ignores_history_loaded_after_cursor(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    assert (await passes.daily_pass(CTX))["cursor"] == 2
    await sql(sqlite_db, "INSERT INTO fin_transactions VALUES (10, 1, 'card', '2022-01-01 00:00:00',"
                         " '2022-01-01', 10, 'USD', 'backfill', NULL)")
    assert (await passes.daily_pass(CTX))["reviewed"] == 0
    assert await suggestions.seen("tx:10") is None
