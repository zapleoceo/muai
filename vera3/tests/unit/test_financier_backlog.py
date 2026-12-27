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
    backlog_state,
    card,
    event_review,
    flag,
    gate,
    passes,
    resume,
    review,
    review_memory,
    review_propose,
    suggestion_groups,
    suggestions,
)
from dashboard.console.studio_team import repo
from financier_support import NOW, PLAN_DDL, create_tables, ddl, install, sql
from test_financier_events import _body, _seed
from test_financier_passes import CTX, _sim
from vera_shared.finance import (
    explain_owner_rules,
    explain_pass,
    explain_rules,
    explain_view,
    explain_write,
)
from vera_shared.llm import broker_client, broker_job_calls
from vera_shared.llm.broker_errors import BrokerJobPending

pytestmark = pytest.mark.asyncio
DONE = '{"done":{"summary":"reviewed"}}'
COLUMNS = ("ALTER TABLE fin_transactions ADD COLUMN updated_at TIMESTAMP",
           "ALTER TABLE event_money ADD COLUMN created_at TIMESTAMP",
           "ALTER TABLE fin_transactions ADD COLUMN status TEXT",
           "ALTER TABLE fin_transactions ADD COLUMN explained_by TEXT",
           "ALTER TABLE fin_transactions ADD COLUMN explanation TEXT",
           "ALTER TABLE fin_transactions ADD COLUMN explained_at TIMESTAMP")
F5 = ("CREATE TABLE fin_explain_rules (id INTEGER PRIMARY KEY, pattern TEXT, explanation TEXT DEFAULT 'Подписка',"
      " direction TEXT, currency TEXT, archived BOOLEAN DEFAULT 0, created_at TIMESTAMP)",
      "CREATE TABLE fin_explanations (tx_id INTEGER PRIMARY KEY, status TEXT DEFAULT 'explained', explanation TEXT,"
      " explained_by TEXT, rule TEXT, confidence REAL, linked_tx_id INTEGER, explained_at TIMESTAMP,"
      " edited_by_owner BOOLEAN NOT NULL DEFAULT 0)",
      "CREATE TABLE fin_auto_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id INTEGER, rule TEXT, action TEXT,"
      " explanation TEXT, run_id TEXT, at TIMESTAMP)")


class Clock:
    now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    for module in (backlog, event_review, gate, review, review_memory, review_propose, suggestion_groups, suggestions,
                   passes):
        monkeypatch.setattr(module, "utc_naive_now", clock)
    monkeypatch.setenv("FINANCIER", "on")
    monkeypatch.setenv("FINANCIER_BACKLOG", "on")
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["telegram","me"]]')
    return clock


@pytest_asyncio.fixture
async def queue(sqlite_db, monkeypatch, clock):
    f7 = await _sim(sqlite_db, monkeypatch)
    await ddl(sqlite_db, F5)
    # Правила и ответы — настоящий код F5: очередь считает объяснённое им же.
    install(monkeypatch, f7, {"vera_shared.finance.explain_rules": explain_rules,
                              "vera_shared.finance.explain_owner_rules": explain_owner_rules,
                              "vera_shared.finance.explain_pass": explain_pass,
                              "vera_shared.finance.explain_view": explain_view,
                              "vera_shared.finance.explain_write": explain_write})
    for statement in COLUMNS:
        await sql(sqlite_db, statement)
    await sql(sqlite_db, "DELETE FROM fin_transactions")
    await sql(sqlite_db, "DELETE FROM event_money")
    return sqlite_db


async def _add(db, ident, name="Shop", amount="-7", at="2026-01-05 09:00:00", kind="card"):
    await sql(db, "INSERT INTO fin_transactions (id, account_id, op_type, at, day, amount, currency, counterparty_raw)"
                  " VALUES (:i, 1, :k, :at, :day, :m, 'USD', :n)",
              {"i": ident, "k": kind, "at": at, "day": at[:10], "m": amount, "n": name})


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
    version = (await backlog_state.state())["rules_version"]
    assert (await backlog_queue.progress(CTX.refs, version, clock.now))["reasons"] == {reason: 1}
    state = await backlog.backlog_pass(CTX, ask)
    assert sum(state["result"].values()) == 1 and state["left"] == 0  # повод погашен, второго круга нет


@pytest.mark.parametrize("at, returns", [
    ("2026-02-08 08:59:59", True), ("2026-02-08 09:00:01", False),
    ("2025-12-02 09:00:01", True), ("2025-12-02 08:59:59", False)])
async def test_a_document_counts_within_34_days_of_the_operation(queue, clock, at, returns):
    await _add(queue, 1, name="Alpha", amount="-1")  # 5 января, 09:00
    ask, _ = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    await sql(queue, "INSERT INTO event_money (id, event_id, amount, currency, occurred_at, origin, created_at) VALUES"
                     " (9, 77, 1, 'USD', :at, 'text', '2026-12-19 11:00:00')", {"at": at})
    version = (await backlog_state.state())["rules_version"]
    found = await backlog_queue.progress(CTX.refs, version, NOW + timedelta(hours=2))
    assert found["reasons"] == ({"document": 1} if returns else {})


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
    monkeypatch.setattr(broker_job_calls, "_post", submit)
    monkeypatch.setattr(broker_client, "_poll_job", AsyncMock(side_effect=[BrokerJobPending(51, 1), (DONE, {})]))
    ask = agent.broker_ask("chat:fast", resume.BACKLOG)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"pending": 1, "wait": 1}
    assert await resume.pending_transactions() == []  # дневной проход чужое задание не трогает
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"known_group": 1, "reviewed": 1} and state["left"] == 0
    submit.assert_awaited_once()
    assert submit.await_args.args[2] == {"queue": "agent.office.finance"}
    assert submit.await_args.args[3]["key_tier"] == "free"


@pytest.mark.parametrize("workflow", ["financier", "financier-nightly", None])
async def test_expired_job_of_another_pass_is_resubmitted_on_free_keys(queue, monkeypatch, clock, workflow):
    monkeypatch.setattr(resume, "utc_naive_now", clock)
    await _add(queue, 1)
    submit = AsyncMock(side_effect=[{"job_id": 50}, {"job_id": 51}])
    poll = AsyncMock(side_effect=[BrokerJobPending(50, 1), BrokerJobPending(51, 1), (DONE, {})])
    monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=None))
    monkeypatch.setattr(broker_job_calls, "_post", submit)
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


async def _answer(db, ident, text, at):
    await sql(db, "UPDATE fin_transactions SET status='explained', explained_by='owner', explanation=:e,"
                  " explained_at=:at, updated_at=:at WHERE id=:i", {"e": text, "at": at, "i": ident})


async def test_owner_answer_reaches_the_rest_of_the_group(queue, clock):
    for ident in range(1, 4):
        await _add(queue, ident)
    await _add(queue, 9, name="Other")
    ask, calls = _model(json.dumps({"tool": "owner.ask", "args": {"question": "Что за магазин?"}}), DONE)
    await backlog.backlog_pass(CTX, ask)
    asked = len(calls)

    async def shared():
        return [r["payload"] for r in await suggestions.open_list()]

    assert [p["question"] for p in await shared()] == ["Что за магазин?"]
    clock.now = NOW + timedelta(hours=1)
    await _answer(queue, 1, "Продукты", clock.now)
    clock.now = NOW + timedelta(hours=2)
    await _add(queue, 4)  # новая операция группы: владелец уже ответил, модель не нужна
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"explained": 1, "group_answer": 1} and len(calls) == asked
    offer, = await shared()
    assert (offer["explanation"], offer["answered_tx_id"], offer["similar"]["tx_ids"]) == ("Продукты", 1, [2, 3, 4])
    await backlog.backlog_pass(CTX, ask)
    assert await shared() == [offer]
    # сами проводки меняет только владелец
    assert await sql(queue, "SELECT id FROM fin_transactions WHERE status IS NOT NULL") == [(1,)]
    await _answer(queue, 2, "Подарки", NOW + timedelta(hours=3))
    await backlog.backlog_pass(CTX, ask)
    offer, = await shared()  # новый ответ заменяет прежнее предложение
    assert (offer["explanation"], offer["similar"]["tx_ids"]) == ("Подарки", [3, 4])
    row, = await suggestions.open_list()
    assert await suggestions.reject(row["id"])
    await backlog.backlog_pass(CTX, ask)
    assert await shared() == []  # отклонённое не возвращается
    await _answer(queue, 3, "Дом", NOW + timedelta(hours=4))
    await backlog.backlog_pass(CTX, ask)
    assert (await shared())[0]["similar"]["tx_ids"] == [4]
    await _answer(queue, 4, "Дом", NOW + timedelta(hours=5))
    await backlog.backlog_pass(CTX, ask)
    assert await shared() == []  # объяснять больше нечего


async def test_rejected_spread_returns_the_group_to_one_review(queue, clock):
    for ident in range(1, 4):
        await _add(queue, ident)
    question = json.dumps({"tool": "owner.ask", "args": {"question": "Что за магазин?"}})
    ask, calls = _model(DONE, question, DONE)
    await backlog.backlog_pass(CTX, ask)
    await _answer(queue, 1, "Продукты", NOW + timedelta(hours=1))
    clock.now = NOW + timedelta(hours=2)
    await backlog.backlog_pass(CTX, ask)
    offer, = await suggestions.open_list()
    clock.now = NOW + timedelta(hours=3)
    assert await suggestions.reject(offer["id"])
    clock.now = NOW + timedelta(hours=4)
    await _add(queue, 4)
    assert (await backlog.dry_run(CTX, clock.now))["outcome"] == {"group": 3}
    assert len(await sql(queue, "SELECT 1 FROM financier_seen WHERE subject LIKE 'tx:%'")) == 3  # отчёт ничего не сбросил
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"known_group": 2, "reviewed": 1} and len(calls) == 3
    asked, = await suggestions.open_list()
    assert asked["kind"] == "question" and asked["payload"]["similar"]["tx_ids"] == [1, 2, 3, 4]
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {}  # один пересмотр, не по кругу
    assert await suggestions.open_list() == [asked]


async def test_answer_withdraws_only_open_proposals_of_its_group(queue, clock):
    await _add(queue, 1)
    await _add(queue, 2)
    await _add(queue, 3)
    await _add(queue, 4, name="Other")
    similar = {"similar": {"tx_ids": [1, 2, 3]}}
    for ident in (1, 2):
        await suggestions.suggest("explanation", str(ident), {"explanation": "Прежнее", **similar}, tx_id=ident)
    await suggestions.ask_owner(3, {"question": "Что это?", **similar})
    await suggestions.ask_owner(1, {"question": "Только об одной операции?"})
    await suggestions.ask_owner(4, {"question": "Что это?", "similar": {"tx_ids": [4]}})
    await sql(queue, "UPDATE financier_suggestions SET status='rejected' WHERE kind='explanation' AND tx_id=1")
    await suggestions.suggest("explanation", "3", {"explanation": "Принятое", **similar}, tx_id=3)
    await sql(queue, "UPDATE financier_suggestions SET status='accepted' WHERE kind='explanation' AND tx_id=3")
    await _answer(queue, 1, "Продукты", NOW)
    await backlog.backlog_pass(CTX)
    left = await sql(queue, "SELECT kind, tx_id, status FROM financier_suggestions ORDER BY status, kind, tx_id")
    assert left == [("explanation", 3, "accepted"), ("explanation", None, "open"), ("question", 1, "open"),
                    ("question", 4, "open"), ("explanation", 1, "rejected")]


async def test_rule_direction_currency_and_old_marks_match_the_rule_code(queue, clock):
    await _add(queue, 1, name="Alpha")
    await _add(queue, 2, name="Alpha", amount="7")
    await sql(queue, "INSERT INTO financier_seen (subject, fingerprint, attempts, outcome, updated_at) VALUES"
                     " ('tx:1', 'old', 0, 'done', :at), ('tx:2', 'old', 0, 'done', :at)", {"at": NOW})
    await sql(queue, "INSERT INTO fin_explain_rules (id, pattern, direction, currency, created_at) VALUES"
                     " (1, 'ALPHA', 'out', 'USD', '2026-12-01'), (2, 'alpha', NULL, 'EUR', '2027-01-01')")

    async def progress():
        found = await backlog_queue.progress(CTX.refs, "aaaaaaaa", NOW)
        return found["done"], found["unknown"], found["reasons"]

    assert await progress() == (1, 1, {})  # отпечаток без отметки, направление и валюта учтены
    await sql(queue, "UPDATE fin_explain_rules SET currency = NULL WHERE id = 2")
    assert await progress() == (0, 0, {"owner_rule": 2})


async def test_model_failure_keeps_jobs_already_sent(queue, monkeypatch, clock):
    monkeypatch.setattr(resume, "utc_naive_now", clock)
    for ident, name in enumerate(("Alpha", "Beta", "Gamma"), start=1):
        await _add(queue, ident, name=name)
    submit = AsyncMock(side_effect=[{"job_id": n} for n in range(51, 59)])
    pending = [BrokerJobPending(n, 1) for n in (51, 52, 53)]
    poll = AsyncMock(side_effect=[*pending, TimeoutError(), BrokerJobPending(54, 1), (DONE, {}), (DONE, {})])
    monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=None))
    monkeypatch.setattr(broker_job_calls, "_post", submit)
    monkeypatch.setattr(broker_client, "_poll_job", poll)
    ask = agent.broker_ask("chat:fast", resume.BACKLOG)
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"pending": 3}
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"failed": 1, "wait": 2}
    assert await resume.pending_transactions(resume.BACKLOG) == [2, 3] and submit.await_count == 3
    monkeypatch.setattr(backlog, "MODEL_REVIEWS", 0)  # предел новых разборов не останавливает уже отправленные
    poll.side_effect = [(DONE, {}), (DONE, {})]
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"reviewed": 2, "wait": 1}
    assert submit.await_count == 3


async def test_live_rule_counts_as_explained_until_it_is_removed(queue):
    await _add(queue, 1, name="Alpha")
    await _add(queue, 2, name=None)
    await sql(queue, "INSERT INTO fin_explain_rules (id, pattern, created_at) VALUES (1, 'alpha', '2026-12-01')")
    ask, _ = _model(DONE)
    state = await backlog.backlog_pass(CTX, ask)
    assert state["result"] == {"explained": 1, "no_data": 1} and (state["done"], state["unknown"]) == (1, 1)
    await sql(queue, "UPDATE fin_explain_rules SET archived = 1")
    state = await backlog.backlog_pass(CTX, ask)
    assert (state["done"], state["unknown"]) == (0, 2)


@pytest.mark.parametrize("switch", ["off", "on"])
async def test_tired_event_returns_only_with_the_switch_and_on_free_keys(sqlite_db, monkeypatch, clock, switch):
    monkeypatch.setenv("FINANCIER_BACKLOG", switch)
    await _seed(sqlite_db)
    await ddl(sqlite_db, F5 + PLAN_DDL)
    await create_tables()
    for statement in COLUMNS:
        if "fin_transactions" in statement:
            await sql(sqlite_db, statement)
    submit = AsyncMock(side_effect=[{"job_id": n} for n in range(51, 59)])
    poll = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=None))
    monkeypatch.setattr(broker_job_calls, "_post", submit)
    monkeypatch.setattr(broker_client, "_poll_job", poll)

    async def cycle():
        await passes.daily_pass(CTX, agent.broker_ask("chat:fast", "financier"))
        await backlog.guarded(CTX, agent.broker_ask("chat:fast", resume.BACKLOG))

    for _ in range(5):
        await cycle()
    assert submit.await_count == 3 and (await _body(sqlite_db))["attempts"] == 3
    assert all("key_tier" not in call.args[3] for call in submit.await_args_list)
    clock.now = NOW + timedelta(hours=25)
    poll.side_effect = [('{"decision":"include","reason":"Оплата проекта"}', {})]
    await cycle()
    if switch == "off":
        assert submit.await_count == 3 and "decision" not in await _body(sqlite_db)
        return
    assert submit.await_count == 4 and submit.await_args.args[3]["key_tier"] == "free"
    assert (await _body(sqlite_db))["decision"] == "include"
    assert (await backlog_state.state())["events"] == {
        "total": 1, "done": 1, "waiting_owner": 0, "left": 0, "closed_reports": 0,
        "closed_no_operation": 0, "no_operation": 0, "waiting_recognition": 0, "unread_media": 0, "retried": 1, "failed": 0}


async def test_dry_run_waits_for_sources_and_sees_answers(queue, monkeypatch):
    await _add(queue, 1)
    await _add(queue, 2)
    await _add(queue, 3, name=None)
    await _answer(queue, 1, "Продукты", NOW)
    assert (await backlog.dry_run(CTX, NOW))["outcome"] == {"explained": 1, "group_answer": 1, "no_data": 1}
    monkeypatch.delenv("VERA_FINANCE_SOURCES")
    assert (await backlog.dry_run(CTX, NOW))["outcome"] == {"explained": 1, "wait": 2}
    assert await sql(queue, "SELECT count(*) FROM financier_suggestions") == [(0,)]


async def test_dry_run_reports_without_writing(queue):
    await _add(queue, 1)
    await _add(queue, 2, name=None)
    report = await backlog.dry_run(CTX, NOW)
    assert report["queue"] == 2 and report["outcome"] == {"group": 1, "no_data": 1} and report["groups"] == 1
    for table in ("financier_seen", "financier_suggestions", "financier_runs", "console_studio_items"):
        assert await sql(queue, f"SELECT count(*) FROM {table}") == [(0,)]


@pytest.mark.parametrize("value", [None, "off", "maybe"])
async def test_switch_is_off_by_default_and_touches_nothing(queue, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("FINANCIER_BACKLOG")
    else:
        monkeypatch.setenv("FINANCIER_BACKLOG", value)
    await _add(queue, 1)
    ask, calls = _model((DONE, {}))
    await backlog.guarded(CTX, ask)
    assert calls == [] and await backlog_state.state() == {}
    assert await sql(queue, "SELECT count(*) FROM financier_seen") == [(0,)]


async def test_switch_needs_the_agent_itself(monkeypatch):
    monkeypatch.setenv("FINANCIER_BACKLOG", "on")
    monkeypatch.setenv("FINANCIER", "off")
    assert flag.backlog_enabled() is False


async def test_broken_queue_is_visible_and_does_not_stop_the_tick(queue, monkeypatch):
    monkeypatch.setattr(backlog, "backlog_pass", AsyncMock(side_effect=TimeoutError))
    await backlog.guarded(CTX, None)
    assert (await backlog_state.state())["error_kind"] == "TimeoutError"
