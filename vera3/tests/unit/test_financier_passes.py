"""F8: дневной разбор и ночной пересчёт — пример SIM без модели, запись итога, повтор без дублей, модель за флагом."""
import json
from decimal import Decimal

import pytest
from dashboard.console.financier import agent, passes, runs
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.tools import Ctx
from financier_support import (
    PLAN_DDL,
    PLAN_ITEM,
    REFS,
    TODAY,
    FakeF7,
    create_runs,
    ddl,
    drop,
    fake_f5,
    install,
    seed_ledger,
)
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
CTX = Ctx(REFS, TODAY)


async def _sim(db, monkeypatch, explained=None):
    await seed_ledger(db)
    await ddl(db, PLAN_DDL)
    await create_runs()
    f7 = FakeF7(feed=[PLAN_ITEM], calls=[])
    install(monkeypatch, f7, fake_f5(explained or {}))
    return f7


async def test_daily_sim_income_closes_plan_links_screenshot_and_records(sqlite_db, monkeypatch):
    f7 = await _sim(sqlite_db, monkeypatch)
    async with sqlite_db() as s:
        await s.execute(text("INSERT INTO inbox_items (id, source_kind, source_ref, status, reaction, tx_id, steps)"
                             " VALUES (5, 'transaction', 'tx:1', 'decided', 'to_finance', 1, '[]')"))
        await s.commit()
    first = await passes.daily_pass(CTX)
    assert ("mark_paid", (31, 1, Decimal("500"))) in f7.calls
    assert first["paid"] == 1 and first["cursor"] == 2 and first["inbox_closed"] == 1 and first["status"] == "ok"
    assert first["unknown"] == 1  # Netflix без плана и правила — неизвестна, модель выключена
    async with sqlite_db() as s:
        link = (await s.execute(text("SELECT event_id, decided_by FROM fin_tx_links WHERE tx_id = 1"))).one()
        why = await s.scalar(text("SELECT explanation FROM fin_explanations WHERE tx_id = 1"))
        item = (await s.execute(text("SELECT status, decided_by FROM inbox_items WHERE id = 5"))).one()
    assert tuple(link) == (77, "server-financier") and why == "Платёж по плану: SIM: оплата за декабрь"
    assert tuple(item) == ("closed", "server-financier")
    assert await runs.daily_cursor() == 2
    again = await passes.daily_pass(CTX)  # повтор: курсор дальше, новых операций нет — ничего не дублируется
    assert again["reviewed"] == 0 and again["cursor"] == 2
    assert [r["kind"] for r in await runs.recent()] == ["daily", "daily"]


async def test_nightly_rebuilds_plan_marks_overdue_and_leaves_summary(sqlite_db, monkeypatch):
    f7 = await _sim(sqlite_db, monkeypatch, {2: {"status": "explained"}})
    summary = await passes.nightly_pass(CTX)
    assert ("rebuild", 9) in f7.calls
    assert summary["created"] == 2 and summary["rebuilt"] == 1 and summary["unknown"] == 0
    assert summary["text"].startswith("Сутки: операций 2, привязано")
    last = (await runs.recent("nightly", 1))[0]
    assert last["status"] == "ok" and last["summary"]["created"] == 2


async def test_missing_dependencies_make_partial_run_not_failure(sqlite_db, monkeypatch):
    await create_runs()
    await drop(sqlite_db, "fin_transactions", "fin_plan_items", "fin_explanations")
    install(monkeypatch)
    daily = await passes.daily_pass(CTX)
    nightly = await passes.nightly_pass(CTX)
    assert daily["status"] == nightly["status"] == "partial"
    assert set(nightly["missing"]) == {"F1", "F5", "F7"}
    assert nightly["net_usd_30d"] is None


async def test_runs_without_journal_are_unavailable(sqlite_db):
    assert isinstance(await runs.record("daily", TODAY, TODAY, "ok", {}), Unavailable)
    assert isinstance(await runs.recent(), Unavailable)
    assert await runs.daily_cursor() == 0


async def test_model_only_with_flag_and_tools_by_description(sqlite_db, monkeypatch):
    await _sim(sqlite_db, monkeypatch)
    replies = iter([
        {"tool": "tx.get", "args": {"tx_id": 2}},
        {"tool": "no.such", "args": {}},
        {"tool": "tx.explain", "args": {"tx_id": 2, "explanation": "Подписка Netflix", "confidence": 0.9}},
        {"done": {"summary": "объяснена", "sources": ["tx.get"]}},
    ])
    seen = []

    async def ask(messages):
        seen.append(messages)
        return json.dumps(next(replies)), {"model": "test-model"}

    monkeypatch.setenv("FINANCIER", "off")
    off = await passes.daily_pass(CTX, ask)
    assert off["unknown"] == 1 and not seen  # выключено — модель не зовётся
    monkeypatch.setenv("FINANCIER", "on")
    async with sqlite_db() as s:
        await s.execute(text("DELETE FROM financier_runs"))
        await s.commit()
    on = await passes.daily_pass(CTX, ask)
    assert on["unknown"] == 0
    assert seen[0][0]["role"] == "system" and "tx.explain" in seen[0][0]["content"]
    assert "нет инструмента no.such" in seen[2][-1]["content"]
    assert (await runs.recent("daily", 1))[0]["model"] == "test-model"


async def test_agent_stops_on_bad_reply_and_step_limit(monkeypatch):
    monkeypatch.setenv("FINANCIER", "on")

    async def garbage(messages):
        return "не json", {}

    assert (await agent.run({}, CTX, garbage)).outcome == "bad_reply"

    async def loops(messages):
        return json.dumps({"tool": "tx.get", "args": {}}), {}

    result = await agent.run({}, CTX, loops)
    assert result.outcome == "steps_exhausted" and len(result.calls) == agent.MAX_STEPS
