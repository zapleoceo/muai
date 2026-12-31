"""Очередь старых операций: доходит до всех, пересматривает адресно, не теряет при сбое и не повторяет вопрос."""
import itertools
import json
from collections import Counter
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from dashboard.console import studio_broker
from dashboard.console.department import roles, store, worker
from dashboard.console.financier import (
    backlog,
    backlog_queue,
    backlog_reads,
    backlog_state,
    card,
    engine_role,
    event_review,
    flag,
    gate,
    passes,
    review,
    review_memory,
    service,
    suggestion_groups,
    suggestions,
)
from dashboard.console.studio_team import repo
from dashboard.console.studio_team import state as st
from financier_support import NOW, ddl, install, sql
from test_financier_passes import CTX, _sim
from vera_shared.finance import (
    explain_owner_rules,
    explain_pass,
    explain_rules,
    explain_view,
    explain_write,
)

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


class Model:
    """Модель за настоящим движком отдела: заменён только HTTP Брокера. Ответы по порядку, последний повторяется."""

    def __init__(self, *replies):
        self.replies, self.calls, self.posts, self.ctx = replies, [], [], CTX

    async def request(self, path, *, post=None, key=None, **params):
        if path.startswith("queues/"):
            return {"ready": True, "key_tier": "subscription"}
        if path == "models":
            return {"data": [{"id": m, "owned_by": m.split("/")[0]} for m in engine_role.MODELS]}
        if path != "jobs":
            return _ANSWERS[int(path.split("/")[1])]
        self.calls.append(post["messages"])
        self.posts.append({**post, **params})
        number, model = next(_JOBS), engine_role.MODELS[0]  # номер запуска у Брокера один на все модели теста
        reply = self.replies[min(len(self.calls), len(self.replies)) - 1]
        down = isinstance(reply, Exception)  # модель недоступна: Брокер запуск не завершил
        _ANSWERS[number] = {
            "job_id": number, "status": "error" if down else "done", "text": None if down else reply,
            "provider": model.split("/")[0], "model": model, "model_served": model, "labels": post["labels"],
            "route": {"queue": engine_role.ROLE.queue, "version": 1, "chosen": {"provider": model.split("/")[0], "model": model}},
            "trace_id": post["trace_id"]}
        return {"job_id": number}

    async def work(self, *, retry=False):
        """Движок доводит до конца события, которые ему отдал проход. `retry` — пауза после сбоя прошла."""
        for row in await store.rows(states=st.ACTIVE) if retry else ():
            await store.save({**row, "due": None})
        for _ in range(60):
            if not [row for row in await store.rows(states=st.ACTIVE) if (row.get("due") or "") <= st.clock()]:
                return
            await worker.tick(schedule=False)
        raise AssertionError("движок не закончил события")


_MODEL, _JOBS, _ANSWERS = Model(), itertools.count(1), {}


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    for module in (backlog, engine_role, event_review, gate, review, review_memory, suggestion_groups, suggestions,
                   passes):
        monkeypatch.setattr(module, "utc_naive_now", clock)
    monkeypatch.setenv("FINANCIER", "on")
    monkeypatch.setenv("FINANCIER_BACKLOG", "on")
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["telegram","me"]]')
    # Роль движка: проходы сюда только кладут события, отвечает на них `Model` через `_model`.
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(engine_role.ROLE)
    monkeypatch.setattr(engine_role, "_next_pass", float("inf"))  # проходы тест зовёт сам
    _model()  # модель прошлого теста сюда не доходит

    async def context(_now):
        return _MODEL.ctx

    async def request(path, **params):
        return await _MODEL.request(path, **params)

    monkeypatch.setattr(service, "context", context)
    monkeypatch.setattr(studio_broker, "request", request)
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


async def _asked(refs=CTX.refs):
    """Операции в очереди владельца: разбор закончен, объяснения нет."""
    found = [tx for named in (True, False) for tx in await backlog_reads.operations(refs, named=named)]
    return sorted(tx["id"] for tx in found if not tx["known"] and tx["outcome"] == "done")


def _model(*replies):
    """Модель теста и запросы, которые до неё дошли."""
    model = Model(*replies)
    _answers(model, CTX)
    return model, model.calls


def _answers(model, ctx):
    """Отвечает движку эта модель, операции он читает в этом контуре."""
    global _MODEL
    _MODEL, model.ctx = model, ctx


async def _run(ctx, model=None):
    """Очередь старых вместе с движком: проход отдаёт разборы модели, движок отвечает, следующий проход доделывает.

    `result` — сумма по всем проходам: `pending` — сколько разборов ушло модели."""
    if model is None:
        return await backlog.backlog_pass(ctx)
    _answers(model, ctx)
    total = Counter()
    for _ in range(10):
        state = await backlog.backlog_pass(ctx, model=True)
        total.update(state["result"])
        if not state["result"].get("pending"):
            return {**state, "result": dict(sorted(total.items()))}
        await model.work()
    raise AssertionError("очередь не дошла до конца")


async def _daily(ctx, model=None):
    """Дневной проход вместе с движком. Ответ — итог первого прохода: что решил код и сколько ушло модели."""
    if model is None:
        return await passes.daily_pass(ctx)
    _answers(model, ctx)
    first = await passes.daily_pass(ctx, await gate.engine(ctx.refs))
    summary = first
    for _ in range(10):
        if not summary["pending"]:
            return first
        await model.work()
        summary = await passes.daily_pass(ctx, await gate.engine(ctx.refs))
    raise AssertionError("дневной проход не дошёл до конца")


async def test_old_operations_reach_review_and_repeat_changes_nothing(queue, monkeypatch):
    for ident in range(1, 4):
        await _add(queue, ident, name=None, amount=f"-{ident}")
    ask, calls = _model(DONE)
    first = await _run(CTX, ask)
    assert (first["total"], first["done"], first["unknown"], first["left"]) == (3, 0, 3, 0)
    assert first["result"] == {"no_data": 3} and not calls  # модели не из чего решать — она не зовётся
    assert first["rules_version"] and first["cursor"] == 3
    again = await _run(CTX, ask)
    assert again["result"] == {} and await suggestions.count() == 0
    # В этой базе есть архив, но нет ленты Пульта. Пустая лента не должна скрывать архив.
    monkeypatch.setattr(card.review_queue, "latest", AsyncMock(return_value={"count": 0, "items": []}))
    assert (await card.financier_card(NOW)).backlog["unknown"] == 3
    await sql(queue, "UPDATE fin_transactions SET status='explained', explained_by='owner' WHERE id = 2")
    assert (await _run(CTX, ask))["done"] == 1


async def test_missing_receipt_source_keeps_operations_waiting(queue, monkeypatch):
    monkeypatch.delenv("VERA_FINANCE_SOURCES")
    await _add(queue, 1, name=None)
    await _add(queue, 2)
    ask, calls = _model(DONE)
    state = await _run(CTX, ask)
    assert state["result"] == {"wait": 2} and (state["unknown"], state["left"]) == (0, 2) and not calls
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["telegram","me"]]')
    assert (await _run(CTX, ask))["result"] == {"no_data": 1, "pending": 1} and len(calls) == 1


async def test_group_takes_one_model_call_and_one_question(queue):
    for ident in range(1, 5):
        await _add(queue, ident)
    await _add(queue, 5, amount="7")  # другое направление — другая группа
    question = json.dumps({"tool": "owner.ask", "args": {"question": "Что за магазин?"}})
    ask, calls = _model(question, DONE, DONE)
    state = await _run(CTX, ask)
    # один разбор на группу: остальные её операции ждут и входят в вопрос без модели
    assert state["left"] == 0 and state["result"] == {"known_group": 3, "pending": 2, "wait": 3} and len(calls) == 3
    event = json.loads(calls[0][-1]["content"].splitlines()[-1])
    assert event["similar_transactions"]["count"] == 4 and "tx_ids" not in event["similar_transactions"]
    assert await suggestions.open_list() == [] and await _asked() == [1, 2, 3, 4, 5]  # вопрос не строка, а сами операции
    await _add(queue, 6)  # новая операция того же контрагента: ответ уже спрошен
    assert (await _run(CTX, ask))["result"] == {"known_group": 1} and len(calls) == 3
    assert await _asked() == [1, 2, 3, 4, 5, 6]  # и встала в ту же очередь владельца


async def test_group_ignores_case_and_spaces_of_any_alphabet(queue):
    for ident, name in enumerate(("Кафе  Ёлка", "кафе ёлка ", "КАФЕ\tЁЛКА", "Кафе Елка"), start=1):
        await _add(queue, ident, name=name)
    ask, calls = _model(json.dumps({"tool": "owner.ask", "args": {"question": "Что это?"}}), DONE, DONE)
    state = await _run(CTX, ask)
    assert state["result"] == {"known_group": 2, "pending": 2, "wait": 2} and len(calls) == 3
    assert await _asked() == [1, 2, 3, 4]


async def test_operations_waiting_elsewhere_do_not_block_the_page(queue, monkeypatch):
    monkeypatch.setattr(backlog, "BATCH", 50)
    for ident in range(1, 56):
        await _add(queue, ident, name=None)
    busy = set(range(1, 51))  # вся первая пачка ждёт ответа модели по событиям дневного прохода
    monkeypatch.setattr(gate, "waiting", AsyncMock(side_effect=lambda *, backlog: set() if backlog else busy))
    state = await _run(CTX, _model(DONE)[0])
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


async def test_failure_keeps_record_and_is_taken_again_after_every_pause(queue, clock, monkeypatch):
    await _add(queue, 1, name=None)
    await _add(queue, 2, name=None, amount="-8")
    real, broken = backlog.review_tx, [True]

    async def review_tx(tx, ctx, engine):
        if broken and tx["id"] == 1:
            raise TimeoutError
        return await real(tx, ctx, engine)

    monkeypatch.setattr(backlog, "review_tx", review_tx)
    first = await backlog.backlog_pass(CTX, model=True)
    assert first["result"] == {"failed": 1, "no_data": 1}  # сбой одной операции не мешает остальным
    state = await backlog.backlog_pass(CTX, model=True)
    assert state["result"] == {} and state["left"] == 1 and state["reasons"] == {"retry_later": 1}
    for attempt in range(1, 12):  # предела попыток нет: после паузы операция берётся снова
        clock.now += review_memory.pause(attempt) + timedelta(seconds=1)
        assert (await backlog.backlog_pass(CTX, model=True))["result"] == {"failed": 1}
        assert (await review_memory.seen("tx:1"))["attempts"] == attempt + 1
    assert review_memory.pause(12) == timedelta(minutes=30)  # пауза растёт до получаса и не дольше
    broken.clear()
    assert (await backlog.backlog_pass(CTX, model=True))["result"] == {}  # пауза ещё идёт
    clock.now += timedelta(minutes=31)
    state = await backlog.backlog_pass(CTX, model=True)
    assert state["result"] == {"no_data": 1} and state["left"] == 0 and state["unknown"] == 2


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
    assert (await _run(CTX, ask))["left"] == 0
    await sql(queue, change)
    clock.now = NOW + timedelta(hours=2)
    version = (await backlog_state.state())["rules_version"]
    assert (await backlog_queue.progress(CTX.refs, version, clock.now))["reasons"] == {reason: 1}
    state = await _run(CTX, ask)
    assert sum(state["result"].values()) == 1 and state["left"] == 0  # повод погашен, второго круга нет


@pytest.mark.parametrize("at, returns", [
    ("2026-02-08 08:59:59", True), ("2026-02-08 09:00:01", False),
    ("2025-12-02 09:00:01", True), ("2025-12-02 08:59:59", False)])
async def test_a_document_counts_within_34_days_of_the_operation(queue, clock, at, returns):
    await _add(queue, 1, name="Alpha", amount="-1")  # 5 января, 09:00
    ask, _ = _model(DONE)
    await _run(CTX, ask)
    await sql(queue, "INSERT INTO event_money (id, event_id, amount, currency, occurred_at, origin, created_at) VALUES"
                     " (9, 77, 1, 'USD', :at, 'text', '2026-12-19 11:00:00')", {"at": at})
    version = (await backlog_state.state())["rules_version"]
    found = await backlog_queue.progress(CTX.refs, version, NOW + timedelta(hours=2))
    assert found["reasons"] == ({"document": 1} if returns else {})


async def test_rules_change_returns_only_model_decisions(queue):
    await _add(queue, 1, name="Alpha")
    await _add(queue, 2, name=None)
    ask, calls = _model(DONE)
    await _run(CTX, ask)
    async with queue() as s:
        await repo.upsert(s, "inbox_agent_rules", "finance", {"text": "new rule"})
        await s.commit()
    state = await _run(CTX, ask)
    assert state["result"] == {"pending": 1} and len(calls) == 2 and state["left"] == 0


async def test_group_hands_one_event_to_the_engine_and_the_rest_waits(queue):
    for ident in (1, 2):
        await _add(queue, ident)
    model, calls = _model(DONE)
    assert (await backlog.backlog_pass(CTX, model=True))["result"] == {"pending": 1, "wait": 1}
    row, = await store.rows()
    assert (row["agent"], row["kind"], row["data"]["payload"]) == (gate.ID, gate.TRANSACTION, {"tx_id": 1, "backlog": True})
    assert await gate.waiting(backlog=True) == {1} and await gate.waiting(backlog=False) == set()
    assert not calls  # сам проход модель не зовёт
    await model.work()
    state = await _run(CTX, model)
    assert state["result"] == {"known_group": 1} and state["left"] == 0 and len(calls) == 1
    post, = model.posts
    assert (post["queue"], post["workflow"]) == ("agent.office.finance", gate.BACKLOG)
    assert len(await store.rows()) == 1 and await gate.waiting(backlog=True) == set()


async def _answer(db, ident, text, at):
    await sql(db, "UPDATE fin_transactions SET status='explained', explained_by='owner', explanation=:e,"
                  " explained_at=:at, updated_at=:at WHERE id=:i", {"e": text, "at": at, "i": ident})


async def test_owner_answer_reaches_the_rest_of_the_group(queue, clock):
    for ident in range(1, 4):
        await _add(queue, ident)
    await _add(queue, 9, name="Other")
    ask, calls = _model(json.dumps({"tool": "owner.ask", "args": {"question": "Что за магазин?"}}), DONE)
    await _run(CTX, ask)
    asked = len(calls)

    async def shared():
        return [r["payload"] for r in await suggestions.open_list()]

    assert await shared() == [] and await _asked() == [1, 2, 3, 9]
    clock.now = NOW + timedelta(hours=1)
    await _answer(queue, 1, "Продукты", clock.now)
    clock.now = NOW + timedelta(hours=2)
    await _add(queue, 4)  # новая операция группы: владелец уже ответил, модель не нужна
    state = await _run(CTX, ask)
    assert state["result"] == {"explained": 1, "group_answer": 1} and len(calls) == asked
    offer, = await shared()
    assert (offer["explanation"], offer["answered_tx_id"], offer["similar"]["tx_ids"]) == ("Продукты", 1, [2, 3, 4])
    await _run(CTX, ask)
    assert await shared() == [offer]
    # сами проводки меняет только владелец
    assert await sql(queue, "SELECT id FROM fin_transactions WHERE status IS NOT NULL") == [(1,)]
    await _answer(queue, 2, "Подарки", NOW + timedelta(hours=3))
    await _run(CTX, ask)
    offer, = await shared()  # новый ответ заменяет прежнее предложение
    assert (offer["explanation"], offer["similar"]["tx_ids"]) == ("Подарки", [3, 4])
    row, = await suggestions.open_list()
    assert await suggestions.reject(row["id"])
    await _run(CTX, ask)
    assert await shared() == []  # отклонённое не возвращается
    await _answer(queue, 3, "Дом", NOW + timedelta(hours=4))
    await _run(CTX, ask)
    assert (await shared())[0]["similar"]["tx_ids"] == [4]
    await _answer(queue, 4, "Дом", NOW + timedelta(hours=5))
    await _run(CTX, ask)
    assert await shared() == []  # объяснять больше нечего


async def test_rejected_spread_returns_the_group_to_one_review(queue, clock):
    for ident in range(1, 4):
        await _add(queue, ident)
    question = json.dumps({"tool": "owner.ask", "args": {"question": "Что за магазин?"}})
    ask, calls = _model(DONE, question, DONE)
    await _run(CTX, ask)
    await _answer(queue, 1, "Продукты", NOW + timedelta(hours=1))
    clock.now = NOW + timedelta(hours=2)
    await _run(CTX, ask)
    offer, = await suggestions.open_list()
    clock.now = NOW + timedelta(hours=3)
    assert await suggestions.reject(offer["id"])
    clock.now = NOW + timedelta(hours=4)
    await _add(queue, 4)
    assert (await backlog.dry_run(CTX, clock.now))["outcome"] == {"group": 3}
    assert len(await sql(queue, "SELECT 1 FROM financier_seen WHERE subject LIKE 'tx:%'")) == 3  # отчёт ничего не сбросил
    state = await _run(CTX, ask)
    assert state["result"] == {"known_group": 2, "pending": 1, "wait": 2} and len(calls) == 3
    assert await suggestions.open_list() == [] and await _asked() == [2, 3, 4]
    assert (await _run(CTX, ask))["result"] == {}  # один пересмотр, не по кругу


async def test_answer_withdraws_only_open_proposals_of_its_group(queue, clock):
    await _add(queue, 1)
    await _add(queue, 2)
    await _add(queue, 3)
    await _add(queue, 4, name="Other")
    similar = {"similar": {"tx_ids": [1, 2, 3]}}
    for ident in (1, 2):
        await suggestions.suggest("explanation", str(ident), {"explanation": "Прежнее", **similar}, tx_id=ident)
    await suggestions.suggest("explanation", "4", {"explanation": "Другая группа", "similar": {"tx_ids": [4]}}, tx_id=4)
    await sql(queue, "UPDATE financier_suggestions SET status='rejected' WHERE kind='explanation' AND tx_id=1")
    await suggestions.suggest("explanation", "3", {"explanation": "Принятое", **similar}, tx_id=3)
    await sql(queue, "UPDATE financier_suggestions SET status='accepted' WHERE kind='explanation' AND tx_id=3")
    await _answer(queue, 1, "Продукты", NOW)
    await backlog.backlog_pass(CTX)
    left = await sql(queue, "SELECT kind, tx_id, status FROM financier_suggestions ORDER BY status, kind, tx_id")
    assert left == [("explanation", 3, "accepted"), ("explanation", None, "open"), ("explanation", 4, "open"),
                    ("explanation", 1, "rejected")]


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


async def test_live_rule_counts_as_explained_until_it_is_removed(queue):
    await _add(queue, 1, name="Alpha")
    await _add(queue, 2, name=None)
    await sql(queue, "INSERT INTO fin_explain_rules (id, pattern, created_at) VALUES (1, 'alpha', '2026-12-01')")
    ask, _ = _model(DONE)
    state = await _run(CTX, ask)
    assert state["result"] == {"explained": 1, "no_data": 1} and (state["done"], state["unknown"]) == (1, 1)
    await sql(queue, "UPDATE fin_explain_rules SET archived = 1")
    state = await _run(CTX, ask)
    assert (state["done"], state["unknown"]) == (0, 2)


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


async def test_switched_off_queue_touches_nothing(queue, monkeypatch):
    monkeypatch.setenv("FINANCIER_BACKLOG", "off")
    await _add(queue, 1)
    await backlog.guarded(CTX)
    assert await store.rows() == [] and await backlog_state.state() == {}
    assert await sql(queue, "SELECT count(*) FROM financier_seen") == [(0,)]


@pytest.mark.parametrize("value", [None, "maybe"])
async def test_queue_is_on_by_default_and_hands_the_review_to_the_engine(queue, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("FINANCIER_BACKLOG")
    else:
        monkeypatch.setenv("FINANCIER_BACKLOG", value)  # непонятное значение — как без переменной
    await _add(queue, 1)
    await backlog.guarded(CTX)
    assert (await backlog_state.state())["result"] == {"pending": 1} and await gate.waiting(backlog=True) == {1}


async def test_switch_needs_the_agent_itself(monkeypatch):
    monkeypatch.setenv("FINANCIER_BACKLOG", "on")
    monkeypatch.setenv("FINANCIER", "off")
    assert flag.backlog_enabled() is False


async def test_broken_queue_is_visible_and_does_not_stop_the_tick(queue, monkeypatch):
    monkeypatch.setattr(backlog, "backlog_pass", AsyncMock(side_effect=TimeoutError))
    await backlog.guarded(CTX)
    assert (await backlog_state.state())["error_kind"] == "TimeoutError"
