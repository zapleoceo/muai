"""Очередь старых операций: доходит до всех, пересматривает адресно, не теряет при сбое и не повторяет вопрос."""
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from dashboard.console.financier import (
    agent,
    backlog,
    backlog_queue,
    card,
    flag,
    gate,
    passes,
    resume,
    review,
    suggestions,
)
from dashboard.console.studio_team import repo
from financier_support import NOW, sql
from test_financier_passes import CTX, _sim
from vera_shared.llm import broker_client
from vera_shared.llm.broker_errors import BrokerJobPending

pytestmark = pytest.mark.asyncio
DONE = '{"done":{"summary":"reviewed"}}'
COLUMNS = ("ALTER TABLE fin_transactions ADD COLUMN updated_at TIMESTAMP",
           "ALTER TABLE event_money ADD COLUMN created_at TIMESTAMP",
           "ALTER TABLE fin_explanations ADD COLUMN explained_at TIMESTAMP",
           "ALTER TABLE fin_explain_rules ADD COLUMN archived BOOLEAN DEFAULT 0",
           "ALTER TABLE fin_explain_rules ADD COLUMN created_at TIMESTAMP",
           "ALTER TABLE fin_explain_rules ADD COLUMN pattern TEXT",
           "ALTER TABLE fin_transactions ADD COLUMN status TEXT",
           "ALTER TABLE fin_transactions ADD COLUMN explained_by TEXT")


class Clock:
    now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    for module in (backlog, gate, review, suggestions, passes):
        monkeypatch.setattr(module, "utc_naive_now", clock)
    monkeypatch.setenv("FINANCIER", "on")
    monkeypatch.setenv("FINANCIER_BACKLOG", "on")
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["telegram","me"]]')
    return clock


@pytest_asyncio.fixture
async def queue(sqlite_db, monkeypatch, clock):
    await _sim(sqlite_db, monkeypatch)
    for statement in COLUMNS:
        await sql(sqlite_db, statement)
    await sql(sqlite_db, "DELETE FROM fin_transactions")
    await sql(sqlite_db, "DELETE FROM event_money")
    return sqlite_db


async def _add(db, ident, name="Shop", amount="-7", at="2026-01-05 09:00:00"):
    await sql(db, "INSERT INTO fin_transactions (id, account_id, op_type, at, day, amount, currency, counterparty_raw)"
                  " VALUES (:i, 1, 'statement', :at, :day, :m, 'USD', :n)",
              {"i": ident, "at": at, "day": at[:10], "m": amount, "n": name})


def _model(*replies):
    calls = []

    async def ask(messages):
        calls.append(messages)
        reply = replies[min(len(calls), len(replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply, {"model": "fixture"}

    return ask, calls


async def test_old_operations_reach_review_and_repeat_changes_nothing(queue):
    for ident in range(1, 4):
        await _add(queue, ident, name=None, amount=f"-{ident}")
    ask, calls = _model(DONE)
    first = await backlog.backlog_pass(CTX, ask)
    assert (first["total"], first["done"], first["unknown"], first["left"]) == (3, 0, 3, 0)
    assert first["result"] == {"no_data": 3} and not calls  # модели не из чего решать — она не зовётся
    assert first["rules_version"] and first["cursor"] == 3
    again = await backlog.backlog_pass(CTX, ask)
    assert again["result"] == {} and await suggestions.count() == 0
    assert (await card.financier_card(NOW)).backlog["unknown"] == 3
    await sql(queue, "UPDATE fin_transactions SET status='explained', explained_by='owner' WHERE id = 2")
    assert (await backlog.backlog_pass(CTX, ask))["done"] == 1


async def test_missing_receipt_source_keeps_operations_waiting(queue, monkeypatch):
    monkeypatch.delenv("VERA_FINANCE_SOURCES")
    await _add(queue, 1, name=None)
    await _add(queue, 2)
    ask, calls = _model(DONE)
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"wait": 2} and (state["unknown"], state["left"]) == (0, 2) and not calls
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["telegram","me"]]')
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"no_data": 1, "reviewed": 1}


async def test_group_takes_one_model_call_and_one_question(queue):
    for ident in range(1, 5):
        await _add(queue, ident)
    await _add(queue, 5, amount="7")  # другое направление — другая группа
    question = json.dumps({"tool": "owner.ask", "args": {"question": "Что за магазин?"}})
    ask, calls = _model(question, DONE, DONE)
    state = await backlog.backlog_pass(CTX, ask)
    assert state["left"] == 0 and state["result"] == {"known_group": 3, "reviewed": 2} and len(calls) == 3
    event = json.loads(calls[0][-1]["content"].splitlines()[-1])
    assert event["similar_transactions"]["count"] == 4 and "tx_ids" not in event["similar_transactions"]
    asked, = await suggestions.open_list()
    assert asked["payload"]["similar"]["tx_ids"] == [1, 2, 3, 4]
    await _add(queue, 6)  # новая операция того же контрагента: ответ уже спрошен
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"known_group": 1} and len(calls) == 3
    asked, = await suggestions.open_list()
    assert asked["payload"]["similar"]["tx_ids"] == [1, 2, 3, 4, 6]  # и вошла в открытый вопрос


async def test_group_ignores_case_and_spaces_of_any_alphabet(queue):
    for ident, name in enumerate(("Кафе  Ёлка", "кафе ёлка ", "КАФЕ\tЁЛКА", "Кафе Елка"), start=1):
        await _add(queue, ident, name=name)
    ask, calls = _model(json.dumps({"tool": "owner.ask", "args": {"question": "Что это?"}}), DONE, DONE)
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"known_group": 2, "reviewed": 2} and len(calls) == 3
    asked, = await suggestions.open_list()
    assert asked["payload"]["similar"]["tx_ids"] == [1, 2, 3]


async def test_operations_waiting_elsewhere_do_not_block_the_page(queue, monkeypatch):
    for ident in range(1, 56):
        await _add(queue, ident, name=None)
    busy = list(range(1, 51))  # вся первая пачка ждёт ответа модели в дневном проходе
    monkeypatch.setattr(resume, "pending_transactions", AsyncMock(side_effect=lambda flow=None: [] if flow else busy))
    state = await backlog.backlog_pass(CTX, _model(DONE)[0])
    assert state["result"] == {"no_data": 5} and state["cursor"] == 55 and state["left"] == 50


async def test_batch_continues_after_restart_and_new_rows_do_not_shift_it(queue, monkeypatch):
    monkeypatch.setattr(backlog, "BATCH", 2)
    for ident in (10, 20, 30):
        await _add(queue, ident, name=None)
    assert (await backlog.backlog_pass(CTX))["left"] == 1
    await _add(queue, 5, name=None)  # старая выписка загрузилась ниже курсора
    assert (await backlog.backlog_pass(CTX))["left"] == 0
    assert await sql(queue, "SELECT count(*) FROM financier_seen WHERE subject LIKE 'tx:%'") == [(4,)]


async def test_fresh_operation_is_left_to_daily_pass(queue):
    await _add(queue, 1, at="2026-12-19 09:00:00")
    state = await backlog.backlog_pass(CTX)
    assert state["result"] == {} and state["reasons"] == {"new": 1}


async def test_model_failure_keeps_record_and_retries_after_rest(queue, clock):
    await _add(queue, 1)
    await _add(queue, 2, name="Other")
    ask, calls = _model(TimeoutError(), TimeoutError(), TimeoutError(), TimeoutError(), TimeoutError(), TimeoutError(),
                        DONE)
    first = await backlog.backlog_pass(CTX, ask)
    assert first["result"] == {"failed": 1, "wait": 1} and len(calls) == 1  # отказ не тратит попытки остальных
    for _ in range(9):
        state = await backlog.backlog_pass(CTX, ask)
    assert len(calls) == 6 and state["left"] == 2 and state["reasons"] == {"retry_later": 2}
    clock.now = NOW + timedelta(hours=25)
    for _ in range(2):
        state = await backlog.backlog_pass(CTX, ask)
    assert state["left"] == 0 and state["unknown"] == 2


@pytest.mark.parametrize("change,reason", [
    ("UPDATE fin_transactions SET counterparty_raw='New', updated_at='2026-12-19 11:00:00' WHERE id=1", "changed"),
    ("INSERT INTO event_money (id, event_id, amount, currency, occurred_at, origin, created_at) VALUES"
     " (9, 77, 1, 'USD', '2026-01-05 10:00:00', 'text', '2026-12-19 11:00:00')", "document"),
    ("INSERT INTO fin_tx_links VALUES (1, 77, 'receipt', 1, 'owner')", "receipt"),
    ("INSERT INTO fin_explain_rules (id, pattern, created_at) VALUES (1, 'alpha', '2026-12-19 11:00:00')", "owner_rule"),
    ("INSERT INTO fin_explanations (tx_id, explained_at) VALUES (1, '2026-12-19 11:00:00')", "explained"),
])
async def test_only_the_affected_operation_returns(queue, clock, change, reason):
    await _add(queue, 1, name="Alpha", amount="-1")
    await _add(queue, 2, name="Beta", amount="-2")
    ask, _ = _model(DONE)
    assert (await backlog.backlog_pass(CTX, ask))["left"] == 0
    await sql(queue, change)
    clock.now = NOW + timedelta(hours=2)
    version = (await backlog_queue.state())["rules_version"]
    assert (await backlog_queue.progress(CTX.refs, version, clock.now))["reasons"] == {reason: 1}
    state = await backlog.backlog_pass(CTX, ask)
    assert sum(state["result"].values()) == 1 and state["left"] == 0  # повод погашен, второго круга нет


async def test_rules_change_returns_only_model_decisions(queue):
    await _add(queue, 1, name="Alpha")
    await _add(queue, 2, name=None)
    ask, calls = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    async with queue() as s:
        await repo.upsert(s, "inbox_agent_rules", "finance", {"text": "new rule"})
        await s.commit()
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"reviewed": 1} and len(calls) == 2 and state["left"] == 0


async def test_pending_job_resumes_and_group_does_not_submit_twice(queue, monkeypatch, clock):
    monkeypatch.setattr(resume, "utc_naive_now", clock)
    for ident in (1, 2):
        await _add(queue, ident)
    monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=None))
    submit = AsyncMock(side_effect=[{"job_id": 51}, {"job_id": 52}])
    monkeypatch.setattr(broker_client, "_post", submit)
    monkeypatch.setattr(broker_client, "_poll_job", AsyncMock(side_effect=[BrokerJobPending(51, 1), (DONE, {})]))
    ask = agent.broker_ask("chat:fast", resume.BACKLOG)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"pending": 1, "wait": 1}
    assert await resume.pending_transactions() == []  # дневной проход чужое задание не трогает
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"known_group": 1, "reviewed": 1} and state["left"] == 0
    submit.assert_awaited_once()
    assert submit.await_args.args[2] == {"queue": "agent.office"}
    assert submit.await_args.args[3]["key_tier"] == "free"


@pytest.mark.parametrize("workflow", ["financier", "financier-nightly", None])
async def test_expired_job_of_another_pass_is_resubmitted_on_free_keys(queue, monkeypatch, clock, workflow):
    monkeypatch.setattr(resume, "utc_naive_now", clock)
    await _add(queue, 1)
    submit = AsyncMock(side_effect=[{"job_id": 50}, {"job_id": 51}])
    poll = AsyncMock(side_effect=[BrokerJobPending(50, 1), BrokerJobPending(51, 1), (DONE, {})])
    monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=None))
    monkeypatch.setattr(broker_client, "_post", submit)
    monkeypatch.setattr(broker_client, "_poll_job", poll)
    await backlog.backlog_pass(CTX, agent.broker_ask("chat:smart", "financier"))
    assert "key_tier" not in submit.await_args.args[3]
    async with backlog_queue.get_session() as s:
        saved = await repo.get_body(s, resume.KIND, "tx:1", lock=False)
        saved = {**saved, "expired": True, "workflow": workflow}
        if workflow is None:
            del saved["workflow"]
        await repo.upsert(s, resume.KIND, "tx:1", saved)
        await s.commit()
    ask = agent.broker_ask("chat:fast", resume.BACKLOG)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"pending": 1}
    assert submit.await_count == 2 and submit.await_args.args[3]["key_tier"] == "free"
    assert await resume.pending_transactions(resume.BACKLOG) == [1] and await resume.pending_transactions() == []
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"reviewed": 1}
    assert submit.await_count == 2


async def test_dry_run_reports_without_writing(queue):
    await _add(queue, 1)
    await _add(queue, 2, name=None)
    report = await backlog.dry_run(CTX, NOW)
    assert report["queue"] == 2 and report["outcome"] == {"group": 1, "no_data": 1} and report["groups"] == 1
    for table in ("financier_seen", "financier_suggestions", "financier_runs", "console_studio_items"):
        assert await sql(queue, f"SELECT count(*) FROM {table}") == [(0,)]


@pytest.mark.parametrize("value", [None, "off", "yes"])
async def test_switch_is_off_by_default_and_touches_nothing(queue, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("FINANCIER_BACKLOG")
    else:
        monkeypatch.setenv("FINANCIER_BACKLOG", value)
    await _add(queue, 1)
    ask, calls = _model((DONE, {}))
    await backlog.guarded(CTX, ask)
    assert calls == [] and await backlog_queue.state() == {}
    assert await sql(queue, "SELECT count(*) FROM financier_seen") == [(0,)]


async def test_switch_needs_the_agent_itself(monkeypatch):
    monkeypatch.setenv("FINANCIER_BACKLOG", "on")
    monkeypatch.setenv("FINANCIER", "off")
    assert flag.backlog_enabled() is False


async def test_broken_queue_is_visible_and_does_not_stop_the_tick(queue, monkeypatch):
    monkeypatch.setattr(backlog, "backlog_pass", AsyncMock(side_effect=TimeoutError))
    await backlog.guarded(CTX, None)
    assert (await backlog_queue.state())["error_kind"] == "TimeoutError"
