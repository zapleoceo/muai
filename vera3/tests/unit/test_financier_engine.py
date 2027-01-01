"""The Financier as an engine role: the real engine over SQLite with a simulated Broker."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from dashboard.console import studio_broker
from dashboard.console.department import role_worker, roles, store, worker
from dashboard.console.financier import (
    backlog_answers,
    card,
    deps_io,
    engine_role,
    event_queue,
    event_review,
    gate,
    minimal,
    passes,
    review_memory,
    runs,
    service,
    suggestions,
)
from dashboard.console.financier.gate import Deferred, Engine
from dashboard.console.studio_team import repo
from fastapi import HTTPException
from financier_support import NOW, REFS, TODAY, sql
from test_financier_backlog import COLUMNS
from test_financier_events import _body, _seed
from test_financier_passes import CTX, _sim
from vera_shared.llm import subscription_route
from vera_shared.llm.agent_registry import TEMPLATES

pytestmark = pytest.mark.asyncio
QUEUE = "agent.office.finance"
DONE = '{"done":{"summary":"Разобрано"}}'
QUESTION = '{"tool":"owner.ask","args":{"question":"Что это за платёж?"}}'
EXPLAIN = '{"tool":"suggest.explanation","args":{"explanation":"Подписка"}}'
INCLUDE = '{"decision":"include","reason":"Оплата проекта"}'


class Broker:
    def __init__(self):
        self.replies, self.jobs, self.posts, self.before_answer = [], {}, [], None
        self.lost = False
        self.steps, self.old, self.after_ready, self.served = list(engine_role.MODELS), False, None, None

    def allowed(self, params):
        """The admission of the Broker: only named models that are steps of the queue now."""
        assert params["key_tier"] == "subscription"
        return [m for m in self.steps if m in params["subscription_models"]]

    async def request(self, path, *, post=None, key=None, **params):
        if path.startswith("queues/"):
            reply = {"ready": True} if self.old else {"ready": bool(self.allowed(params)), "key_tier": "subscription"}
            if self.after_ready:
                self.after_ready()
            return reply
        if path == "jobs":
            number = len(self.jobs) + 1
            self.posts.append({**post, **params})
            if self.lost:
                self.lost = False
                raise studio_broker.BrokerError(502, "нет ответа")
            if self.old:
                raise studio_broker.BrokerError(502, "Брокер отклонил запрос (422)", status=422)
            if not (models := self.allowed(post)):
                raise studio_broker.BrokerError(409, "Конфликт", status=409, kind="subscription_only_unavailable")
            text, model = self.replies.pop(0), self.served or models[0]
            self.jobs[number] = {"job_id": number, "status": "done" if text else "error", "text": text,
                                 "provider": model.split("/")[0], "model": model, "model_served": model,
                                 "route": {"queue": QUEUE, "version": 1, "chosen": {"provider": model.split("/")[0], "model": model}},
                                 "labels": post["labels"], "trace_id": post["trace_id"]}
            return {"job_id": number}
        if path == "models":
            return {"data": [{"id": m, "owned_by": m.split("/")[0]} for m in engine_role.MODELS]}
        if self.before_answer:
            change, self.before_answer = self.before_answer, None
            await change()
        return self.jobs[int(path.split("/")[1])]


@pytest_asyncio.fixture
async def broker(sqlite_db, monkeypatch):
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(engine_role.ROLE)
    monkeypatch.setenv("FINANCIER", "on")
    monkeypatch.setenv("FINANCIER_BACKLOG", "off")  # очередь старых — в своих тестах
    monkeypatch.setenv("FINANCIER_NIGHT_HOUR", str((datetime.now(service.ZONE).hour + 12) % 24))
    monkeypatch.setattr(passes, "utc_naive_now", lambda: NOW)

    async def context(_now):
        return CTX

    async def refs():
        return REFS

    monkeypatch.setattr(service.schema, "_checked", True)  # таблиц здесь меньше, чем на проде
    monkeypatch.setattr(service, "context", context)
    monkeypatch.setattr(service.scope, "confirmed_refs", refs)
    fake = Broker()
    monkeypatch.setattr(studio_broker, "request", fake.request)
    return fake


async def _one_operation(db, monkeypatch):
    f7 = await _sim(db, monkeypatch)
    await sql(db, "DELETE FROM fin_transactions WHERE id<>1")
    return f7


async def _tick(times=1, *, intake=False):
    engine_role._next_pass = 0.0 if intake else float("inf")
    for _ in range(times):
        await worker.tick(schedule=False)
        engine_role._next_pass = float("inf")


async def _events():
    return await store.rows()


async def _now():
    """The pause of the engine is over: every waiting event may go on."""
    for row in await store.rows(states=worker.ACTIVE):
        await store.save({**row, "due": None})


async def _review(limit=5):
    waiting = set()
    return await event_review.review_events(CTX, Engine(), limit, waiting), waiting


async def _written(db):
    return await sql(db, "SELECT kind, tx_id FROM financier_suggestions ORDER BY id")


async def test_a_question_of_the_model_is_not_stored_the_operation_itself_waits(sqlite_db, monkeypatch, broker):
    f7 = await _one_operation(sqlite_db, monkeypatch)
    f7.feed.clear()  # объяснение по плану и вопрос рядом не стоят
    broker.replies = [QUESTION, DONE]
    await _tick(2, intake=True)
    assert len(broker.posts) == 1 and ("question", 1) not in await _written(sqlite_db)
    await _tick(3)
    assert ("question", 1) not in await _written(sqlite_db)  # вопрос не строка: операция сама стоит в очереди владельца
    assert (await review_memory.seen("tx:1"))["outcome"] == "done"
    assert (await review_memory.seen("tx:1"))["fingerprint"].startswith("m")
    await _tick(3, intake=True)
    assert len(await _events()) == 1 and len(broker.posts) == 2
    assert await runs.last_value("daily", "cursor") == 1
    # The engine fixture omits the dashboard ledger. Isolate only the card's separate read.
    monkeypatch.setattr(card.review_queue, "latest", AsyncMock(return_value={"count": 1, "items": [{"open": True}]}))
    assert (await card.financier_card(NOW)).model == engine_role.MODELS[0]
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]


async def test_inbox_item_is_confirmed_after_the_answer_of_the_model(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    await sql(sqlite_db, "INSERT INTO inbox_items (id, source_kind, source_ref, status, reaction, tx_id, steps)"
                         " VALUES (5, 'transaction', 'tx:1', 'decided', 'to_finance', 1, '[]')")
    broker.replies = [DONE]
    await _tick(intake=True)
    last, = await runs.recent("daily", 1, with_summary=True)
    assert (last["status"], last["summary"]["pending"], last["summary"]["inbox"]) == ("partial", 1, 0)
    assert await review_memory.seen("inbox:5") is None
    await _tick(2)
    await _tick(intake=True)
    last, = await runs.recent("daily", 1, with_summary=True)
    assert (last["status"], last["summary"]["cursor"], last["summary"]["inbox"]) == ("ok", 1, 1)
    assert (await review_memory.seen("inbox:5"))["outcome"] == "done"


async def test_late_verified_vera_receipt_reopens_review(sqlite_db, monkeypatch, broker):
    f7 = await _one_operation(sqlite_db, monkeypatch)
    f7.feed.clear()  # объяснение по плану и вопрос рядом не стоят

    def ask(question):
        return json.dumps({"tool": "owner.ask", "args": {"question": question}})

    broker.replies = [ask("Есть ли чек для перевода?"), DONE, ask("За какой заказ пришёл подтверждённый перевод?"), DONE]
    await _tick(5, intake=True)
    assert '"status":"candidate"' in broker.posts[0]["messages"][-1]["content"].replace(" ", "") and len(broker.posts) == 2
    assert (await review_memory.seen("tx:1"))["outcome"] == "done"  # вопрос не строка: операция ждёт владельца в очереди
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (1, 77, 'receipt', 1, 'owner')")
    await _tick(6, intake=True)
    assert '"status":"confirmed"' in broker.posts[2]["messages"][-1]["content"].replace(" ", "")
    assert not [x for x in await suggestions.open_list() if x["kind"] == "question"]
    await _tick(3, intake=True)
    assert len(broker.posts) == 4 and len(await _events()) == 2


async def test_the_request_has_one_instruction_and_no_paid_or_private_fields(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = [DONE]
    await _tick(2, intake=True)
    post, = broker.posts
    system = post["messages"][0]["content"]
    assert system.count(TEMPLATES["finance"]) == 1 and "owner.ask" in system
    assert (post["queue"], post["workflow"]) == ("agent.office.finance", "financier") and "max_tokens" not in post
    assert "максимум" not in system and "Без done результат отбрасывается" in system
    assert (post["key_tier"], post["subscription_models"]) == ("subscription", list(engine_role.MODELS))
    assert "no_paid" not in post and "скрин перевода" not in json.dumps(post, ensure_ascii=False)


async def test_failed_write_keeps_the_answer_and_repeats_without_the_model(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    for statement in COLUMNS:
        await sql(sqlite_db, statement)
    broker.replies = [EXPLAIN, DONE]
    real, broken = review_memory.remember_receipts, [True]

    async def fails_once(*args):
        if broken:
            broken.pop()
            raise RuntimeError("database")
        await real(*args)

    await sql(sqlite_db, "DELETE FROM fin_plan_items")
    await sql(sqlite_db, "DELETE FROM event_money")
    monkeypatch.setattr(engine_role.review_assess, "plan_item_for", lambda *_: None)
    monkeypatch.setattr(review_memory, "remember_receipts", fails_once)
    await _tick(4, intake=True)
    row, = await _events()
    assert row["state"] == "running" and row["failures"] == 1
    assert await _written(sqlite_db) == [] and await review_memory.seen("tx:1") is None
    await store.save({**row, "due": None})
    await _tick()
    assert await _written(sqlite_db) == [("explanation", 1)] and len(broker.posts) == 2


async def test_owner_refusal_is_told_to_the_model_and_never_returns(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    await suggestions.refuse([1])
    broker.replies = [QUESTION, DONE]
    await _tick(5, intake=True)
    assert json.loads(broker.posts[1]["messages"][-1]["content"]) == {"tool": "owner.ask", "result": False}
    assert await sql(sqlite_db, "SELECT count(*) FROM financier_suggestions WHERE kind='question'") == [(1,)]


async def test_changed_operation_starts_the_review_again(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)

    async def changed():
        await sql(sqlite_db, "UPDATE fin_transactions SET description='новое' WHERE id=1")

    broker.replies, broker.before_answer = [DONE, DONE], changed
    await _tick(2, intake=True)
    assert await review_memory.seen("tx:1") is None
    await _tick(2)
    assert (await review_memory.seen("tx:1"))["outcome"] == "done" and len(broker.posts) == 2


async def test_unusable_answers_are_asked_again_and_the_event_stays_in_work(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = ["мусор", '{"done":{"summary":" "}}'] * 3 + [DONE]
    await _tick(2, intake=True)
    for asked in range(1, 7):
        row, = await _events()
        assert (row["state"] in worker.ACTIVE, len(broker.posts)) == (True, asked)
        assert await review_memory.seen("tx:1") is None
        await _now()
        await _tick(2, intake=True)
    assert "Прошлый ответ не принят" in broker.posts[1]["messages"][-1]["content"]
    row, = await _events()
    assert row["state"] == "done" and len(broker.posts) == 7
    assert (await review_memory.seen("tx:1"))["outcome"] == "done"
    await _tick(intake=True)
    assert await runs.last_value("daily", "cursor") == 1


async def test_a_failed_model_call_is_repeated_by_a_new_event_after_the_pause(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = [None] * 20
    for _ in range(8):
        await _tick(2, intake=True)
        await _now()
        await _tick()
    events = await _events()
    assert [row["state"] for row in events] == ["failed"] and "Брокер не завершил запрос" in events[0]["error"]
    assert await runs.last_value("daily", "cursor") == 0  # операция ждёт: курсор стоит, пауза ещё идёт
    posts = len(broker.posts)
    monkeypatch.setattr(gate, "utc_naive_now", lambda: datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=2))
    broker.replies = [DONE]
    await _tick(3, intake=True)
    assert sorted(row["state"] for row in await _events()) == ["done", "failed"] and len(broker.posts) == posts + 1
    assert (await review_memory.seen("tx:1"))["outcome"] == "done"


async def test_a_write_that_fails_is_repeated_without_the_model(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    real, broken = review_memory.remember_receipts, [True]

    async def fails(*args):
        if broken:
            raise RuntimeError("database")
        await real(*args)

    monkeypatch.setattr(review_memory, "remember_receipts", fails)
    broker.replies = [DONE]
    await _tick(2, intake=True)
    for _ in range(5):
        await _now()
        await _tick()
    row, = await _events()
    assert row["state"] in worker.ACTIVE and "RuntimeError" in row["error"] and len(broker.posts) == 1
    assert await review_memory.seen("tx:1") is None
    broken.clear()
    await _now()
    await _tick()
    row, = await _events()
    assert row["state"] == "done" and len(broker.posts) == 1
    assert (await review_memory.seen("tx:1"))["outcome"] == "done"


async def _engine_tables(db):
    return json.dumps([[str(v) for v in row] for table in ("runs", "steps", "calls")
                       for row in await sql(db, f"SELECT * FROM department_{table}")])


NAMED = '{"tool":"owner.ask","args":{"question":"Is SIM client 777.125 a salary?"}}'


@pytest.mark.parametrize("last", ['{"done":{"summary":"SIM client paid 777.125"}}', "SIM client 777.125"])
async def test_a_finished_operation_leaves_no_names_or_sums(sqlite_db, monkeypatch, broker, last):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = [NAMED, last, DONE]
    await _tick(3, intake=True)
    assert "SIM client" in await _engine_tables(sqlite_db)
    await _tick()
    await _now()  # непригодный ответ: модель спрашивают снова
    await _tick(2)
    row, = await _events()
    assert row["state"] == "done" and row["actions"] == [] and "memo" not in row
    stored = await _engine_tables(sqlite_db)
    assert "SIM" not in stored and "777.125" not in stored and "sonnet" in stored


@pytest.mark.parametrize("place", ["service.cycle", "review_assess.assess", "tools.call", "review_memory.remember_receipts"])
async def test_an_error_with_data_stays_out_of_the_journal_and_the_logs(
        sqlite_db, monkeypatch, broker, caplog, place):
    caplog.set_level("INFO")
    await _one_operation(sqlite_db, monkeypatch)
    if place != "service.cycle":
        await service.cycle(datetime.now(UTC))

    async def broken(*_args, **_kwargs):
        raise HTTPException(409, "SIM client 777.125")

    module, name = place.split(".")
    monkeypatch.setattr(getattr(engine_role, module), name, broken)
    broker.replies = [NAMED, DONE]
    for _ in range(4):
        await _tick(intake=True)
        await _now()
    told = json.dumps([[row["trace"], row.get("error"), row.get("answer")] for row in await _events()])
    runs_ = json.dumps([str(row) for row in await sql(sqlite_db, "SELECT * FROM financier_runs")])
    for word in ("SIM client", "777.125"):
        assert word not in told and word not in caplog.text and word not in runs_
    assert "HTTPException" in told + caplog.text


async def test_a_finished_handoff_leaves_no_reason(sqlite_db, broker):
    await _seed(sqlite_db)
    broker.replies = ['{"decision":"include","reason":"Ivan paid 777.125"}']
    await _review()
    await _tick(2)
    stored = await _engine_tables(sqlite_db)
    assert "Ivan" not in stored and "777.125" not in stored
    assert (await _body(sqlite_db))["reason"] .startswith("Ivan paid")


async def test_an_explained_operation_needs_no_model(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)

    async def explained(_tx):
        return {"rule": "owner", "explanation": "Подписка"}

    await service.cycle(datetime.now(UTC))
    monkeypatch.setattr(engine_role.review_assess.deps_plan, "rule_explanation", explained)
    await _tick()
    assert not broker.posts and (await review_memory.seen("tx:1"))["fingerprint"].startswith("d")


async def test_inbox_handoff_is_decided_once(sqlite_db, broker):
    await _seed(sqlite_db)
    broker.replies = [INCLUDE]
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert (await _body(sqlite_db))["decision"] == "include"
    assert await _review() == ((0, 0), set())
    assert len(await _events()) == len(broker.posts) == 1
    assert "secret" not in json.dumps(broker.posts)


async def test_a_decided_handoff_is_reviewed_again_when_its_operation_arrives(sqlite_db, broker):
    await _seed(sqlite_db)
    broker.replies = [INCLUDE, '{"decision":"exclude","reason":"Дубликат"}']
    assert await deps_io.inbox_count() == 1
    await _review()
    await _tick(2)
    assert await deps_io.inbox_count() == 0
    system = broker.posts[0]["messages"][0]["content"]
    assert all(label in system for label in ("role instruction", "project instruction"))
    body = await _body(sqlite_db)
    assert (body["project"], body["source"], body["decision"], body["tx_id"]) == ("veranda", "telegram", "include", None)
    assert "Учесть" in (await event_queue.event_results([81]))[81]
    await sql(sqlite_db, "UPDATE inbox_items SET updated_at='2027-01-01 00:00:00'")
    assert await _review() == ((0, 0), set())
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (1,81,'receipt',1,'owner')")
    assert await event_queue.event_results([81]) == {}
    assert await _review() == ((0, 0), set())  # операции чека ещё нет в личном контуре
    await sql(sqlite_db, "INSERT INTO fin_accounts VALUES (1,'Mine','USD','mono:k1')")
    await sql(sqlite_db, "INSERT INTO fin_transactions VALUES (1,1,'statement',:at,:day,50,'USD','shop',NULL)",
              {"at": NOW, "day": TODAY})
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert await _review() == ((0, 0), set()) and len(broker.posts) == 2
    assert (await _body(sqlite_db))["tx_id"] == 1
    assert "Исключить" in (await event_queue.event_results([81]))[81]


async def test_an_unusable_handoff_answer_is_asked_again(sqlite_db, broker):
    await _seed(sqlite_db)
    broker.replies = ['{"decision":"done"}', "мусор", INCLUDE]
    await _review()
    for _ in range(3):
        assert "decision" not in (await _body(sqlite_db) or {})
        await _tick(2)
        await _now()
    row, = await _events()
    assert row["state"] == "done" and len(broker.posts) == 3
    assert (await _body(sqlite_db))["decision"] == "include"


async def test_a_handoff_rerouted_during_the_review_gets_no_decision(sqlite_db, broker):
    await _seed(sqlite_db)

    async def rerouted():
        await sql(sqlite_db, "UPDATE inbox_items SET reaction='no_action'")

    broker.replies, broker.before_answer = [INCLUDE], rerouted
    await _review()
    await _tick(2)
    row, = await _events()
    assert row["state"] == "done" and not await _body(sqlite_db)
    assert await _review() == ((0, 0), set()) and len(broker.posts) == 1


async def test_a_failed_handoff_waits_its_pause_and_goes_to_the_subscription(sqlite_db, broker):
    await _seed(sqlite_db)
    for _ in range(5):
        now = await event_review.handover(81)
        await event_review.save(now.row, now.policy, now.previous, None)
    assert (await _body(sqlite_db))["attempts"] == 5
    assert await _review() == ((0, 0), set())  # пауза после сбоя
    assert await _events() == []
    old = {**(await _body(sqlite_db)), "at": (NOW - timedelta(days=30)).isoformat()}
    async with sqlite_db() as s:
        await repo.upsert(s, event_review.KIND, "81", old)
    broker.replies = [INCLUDE]
    assert await _review() == ((0, 0), {81})  # предела попыток нет
    await _tick(2)
    assert [post["key_tier"] for post in broker.posts] == ["subscription"]
    assert (await _body(sqlite_db))["decision"] == "include"


async def test_old_and_new_operations_use_the_subscription_and_never_a_paid_key(broker):
    for backlog in (True, False):
        row = {"data": {"payload": {"backlog": backlog}}}
        request = engine_role._request(row, [{"role": "user", "content": "x"}], {})
        post = await role_worker.payload(engine_role.ROLE, {"priority": "batch"}, request, "t")
        assert post["key_tier"] == "subscription" and post["subscription_models"] == list(engine_role.MODELS)
        assert post["workflow"] == (gate.BACKLOG if backlog else "financier")


async def test_the_engine_refuses_a_paid_key():
    request = roles.Request([{"role": "user", "content": "x"}], {"key_tier": "paid"})
    with pytest.raises(ValueError, match="paid"):
        await role_worker.payload(engine_role.ROLE, {"priority": "batch"}, request, "t")


async def test_the_dashboard_registers_the_role_under_the_switch_of_the_financier(monkeypatch):
    from dashboard import app  # noqa: F401 — registration happens on import

    monkeypatch.delenv("FINANCIER", raising=False)
    assert roles.ROLES["finance"] is engine_role.ROLE and engine_role.ROLE.enabled()  # включён по умолчанию
    monkeypatch.setenv("FINANCIER", "off")
    assert not engine_role.ROLE.enabled()


async def test_changed_handoff_drops_the_old_decision(sqlite_db, broker):
    await _seed(sqlite_db)

    async def changed():
        await sql(sqlite_db, "UPDATE event_money SET amount=70")

    broker.replies, broker.before_answer = [INCLUDE, INCLUDE], changed
    await _review()
    await _tick(2)
    assert not await _body(sqlite_db)
    await _review()
    await _tick(2)
    assert (await _body(sqlite_db))["decision"] == "include" and len(broker.posts) == 2


async def test_a_switched_off_financier_leaves_the_event_in_the_queue(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    await service.cycle(datetime.now(UTC))
    monkeypatch.setenv("FINANCIER", "off")
    assert await service.cycle(datetime.now(UTC)) == []
    await _tick(2, intake=True)
    assert [row["state"] for row in await _events()] == ["queued"] and not broker.posts
    monkeypatch.setenv("FINANCIER", "on")
    broker.replies = [DONE]
    await _tick(2)
    assert [row["state"] for row in await _events()] == ["done"]


async def test_backlog_keeps_its_workflow_and_remembers_the_group(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    await sql(sqlite_db, "DELETE FROM event_money")
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["telegram","me"]]')
    monkeypatch.setattr(engine_role.review_assess, "plan_item_for", lambda *_: None)
    tx, = await passes.deps_ledger.transactions(REFS, tx_id=1)
    group = engine_role.account_group(tx)
    policy = await engine_role.review_assess.finance_policy()
    found = await engine_role.review_assess.assess(tx, CTX)
    engine = Engine(backlog=True)

    async def similar(_refs, _tx):
        return {"count": 1, "tx_ids": [1], "first_day": TODAY}

    monkeypatch.setattr(backlog_answers, "similar", similar)
    with pytest.raises(Deferred):
        await engine_role.review.review_tx(tx, CTX, engine)
    assert not found.evidence and engine.busy == {group}
    assert await gate.waiting(backlog=True) == {1} and await gate.waiting(backlog=False) == set()
    broker.replies = ['{"tool":"tx.get","args":{}}', DONE]
    await _tick(4)
    assert [(post["key_tier"], post["workflow"]) for post in broker.posts] == [("subscription", gate.BACKLOG)] * 2
    assert (await review_memory.seen(group))["fingerprint"] == engine_role.rules_version(policy)


async def _with_texts(db, monkeypatch):
    await _one_operation(db, monkeypatch)
    await sql(db, "UPDATE fin_transactions SET description='Аренда за январь'")
    await sql(db, "INSERT INTO fin_tx_links VALUES (1, 77, 'receipt', 1, 'owner')")
    await sql(db, "UPDATE event_money SET excerpt='Чек кафе, карта 4111 1111 1111 1111' WHERE event_id=77")


async def test_the_role_reads_the_texts_without_card_numbers(sqlite_db, monkeypatch, broker):
    await _with_texts(sqlite_db, monkeypatch)
    broker.replies = ['{"tool":"vera.receipts","args":{}}', DONE]
    await _tick(4, intake=True)
    sent = json.dumps(broker.posts, ensure_ascii=False)
    assert "Аренда за январь" in sent and "Чек кафе" in sent and "4111" not in sent


async def test_a_corrected_receipt_opens_the_operation_once(sqlite_db, monkeypatch, broker):
    await _with_texts(sqlite_db, monkeypatch)
    broker.replies = [DONE, DONE]
    tx, = await passes.deps_ledger.transactions(REFS, tx_id=1)
    with pytest.raises(Deferred):
        await engine_role.review.review_tx(tx, CTX, Engine())
    await _tick(3)
    assert (await engine_role.review.review_tx(tx, CTX, Engine()))["skipped"] is True
    await sql(sqlite_db, "UPDATE event_money SET excerpt='Чек аптеки' WHERE event_id=77")
    with pytest.raises(Deferred):
        await engine_role.review.review_tx(tx, CTX, Engine())
    await _tick(3)
    assert (await engine_role.review.review_tx(tx, CTX, Engine()))["skipped"] is True and len(broker.posts) == 2


async def _again():
    row, = await _events()
    await store.save({**row, "due": "2020-01-01T00:00:00+00:00"})
    await _tick()


@pytest.mark.parametrize("steps", [["gemini/gemini-3.5-flash"], ["claude-sub/claude-haiku-5-5"], []])
async def test_nothing_is_sent_while_the_queue_has_no_named_model(sqlite_db, monkeypatch, broker, steps):
    await _with_texts(sqlite_db, monkeypatch)
    broker.steps = steps
    await _tick(3, intake=True)
    assert broker.posts == [] and [row["state"] for row in await _events()] == ["queued"]


async def test_a_broker_without_the_ban_gets_no_data(sqlite_db, monkeypatch, broker):
    await _with_texts(sqlite_db, monkeypatch)
    broker.old = True
    await _tick(3, intake=True)
    assert broker.posts == [] and [row["state"] for row in await _events()] == ["queued"]


async def test_a_queue_changed_after_the_check_starts_no_model(sqlite_db, monkeypatch, broker):
    await _with_texts(sqlite_db, monkeypatch)
    broker.after_ready = lambda: setattr(broker, "steps", ["gemini/gemini-3.5-flash"])
    await _tick(intake=True)
    post, = broker.posts
    assert post["subscription_models"] == list(engine_role.MODELS) and broker.jobs == {}
    row, = await _events()
    assert row["state"] == "queued" and "не отправлен" in row["error"]


async def test_a_lost_request_is_not_repeated_into_a_changed_queue(sqlite_db, monkeypatch, broker):
    await _with_texts(sqlite_db, monkeypatch)
    broker.lost, broker.replies = True, [DONE]
    await _tick(intake=True)
    broker.steps = ["gemini/gemini-3.5-flash"]
    await _again()
    assert len(broker.posts) == 1
    broker.steps = ["codex-sub/gpt-6.1-sol"]
    broker.after_ready = lambda: setattr(broker, "steps", [])  # changed between the check and the repeat
    await _again()
    assert len(broker.posts) == 2 and broker.jobs == {} and [r["state"] for r in await _events()] == ["sending"]
    broker.steps, broker.after_ready = ["codex-sub/gpt-6.1-sol"], None
    await _again()
    assert len(broker.jobs) == 1 and len({post["trace_id"] for post in broker.posts}) == 1
    assert all(post["key_tier"] == "subscription" for post in broker.posts)


@pytest.mark.parametrize("legacy", [
    {"request": {"no_paid": True}, "target": {"queue": "agent.office"}}, {"target": {"queue": "agent.office"}},
    {"request": {"no_paid": True}}, {"request": {"key_tier": "free"}},
    {"request": {"key_tier": "subscription", "subscription_models": ["claude-sub/claude-haiku-5-5"]}}])
async def test_an_unprotected_stored_request_never_goes_out(sqlite_db, monkeypatch, broker, legacy):
    await _with_texts(sqlite_db, monkeypatch)
    broker.lost = True
    await _tick(intake=True)
    row, = await _events()
    call = await store.last_call(row["id"])
    base = {k: v for k, v in call["request"].items() if k not in ("key_tier", "subscription_models")}
    changed = {"request": base | legacy["request"]} if "request" in legacy else {}
    await store.save_call({**call, **changed, "target": legacy.get("target", call["target"])})
    await _again()
    row, = await _events()
    assert len(broker.posts) == 1 and broker.jobs == {}
    assert row["state"] == "failed" and "не повторён" in row["error"]


@pytest.mark.parametrize("served", ["gemini/gemini-3.5-flash", "claude-sub/claude-haiku-5-5"])
async def test_an_answer_of_another_model_is_not_used(sqlite_db, monkeypatch, broker, served):
    await _with_texts(sqlite_db, monkeypatch)
    broker.served, broker.replies = served, [QUESTION]
    await _tick(3, intake=True)
    row, = await _events()
    assert (row["state"], len(broker.posts)) == ("failed", 1) and "не та модель" in row["error"]
    assert ("question", 1) not in await _written(sqlite_db)


def _job(**fields):
    model = engine_role.MODELS[0]
    return {"provider": "claude-sub", "model": model, "model_served": model,
            "route": {"queue": QUEUE, "version": 1, "chosen": {"provider": "claude-sub", "model": model}}} | fields


@pytest.mark.parametrize(("fields", "ok"), [
    ({}, True), ({"model_served": None}, True), ({"model_served": "claude-sonnet-5-5"}, True),
    ({"model_served": "claude-opus-5-6"}, False), ({"model": "codex-sub/gpt-6.1-sol"}, False),
    ({"provider": "gemini"}, False), ({"provider": "codex-sub"}, False), ({"provider": None}, False),
    ({"route": None}, False), ({"route": {"queue": "agent.office", "version": 1, "chosen": {}}}, False)])
def test_who_answered(fields, ok):
    assert subscription_route.served_in(_job(**fields), QUEUE, engine_role.MODELS) is ok


@pytest.mark.parametrize("models", [(), ("anthropic/claude-sonnet-5-5",), (*engine_role.MODELS, "gemini/x")])
def test_only_subscription_models_can_be_named(models):
    with pytest.raises(ValueError):
        subscription_route.only_these(models)


def test_the_role_needs_its_list_of_models():
    with pytest.raises(ValueError, match="subscription_only"):
        roles.register(replace(engine_role.ROLE, models=()))


@pytest.mark.parametrize("body", [{"error": {"type": "subscription_only_unavailable"}},
                                  {"detail": {"error": {"type": "subscription_only_unavailable"}}}])
def test_the_refusal_of_the_broker_is_recognised(body):
    assert studio_broker._kind(httpx.Response(409, json=body)) == "subscription_only_unavailable"
    assert studio_broker._kind(httpx.Response(409, json={"detail": {"existing_job_id": 1}})) is None


@pytest.mark.parametrize("text", ["OTP: 123456", "Код подтверждения 4821", "CVV 123", "CVV2: 123", "ПИН-код 1234"])
def test_a_text_with_a_code_is_hidden_whole(text):
    shown = minimal.tx_fields({"id": 1, "amount": 5, "description": f"Перевод {text}"})["description"]
    assert shown == minimal.MASK


@pytest.mark.parametrize(("text", "secret"), [
    ("карта 4111111111111111", "4111111111111111"), ("пароль: hunter2secret", "hunter2secret"),
    ("IBAN UA213223130000026007233566001", "UA2132"), ("".join(('ключ ', 'sk-ant-a', 'bcdefghi', 'jklmnop1', '234')), "abcdefghijk")])
def test_bank_secrets_are_hidden(text, secret):
    assert secret not in str(minimal.obligation_fields({"id": 1, "terms": text}))


async def test_a_spent_quota_is_not_an_attempt(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = [None, DONE]
    await _tick(1, intake=True)
    broker.jobs[1] |= {"error_code": "quota_exhausted",
                       "retry_at": (datetime.now(UTC) + timedelta(hours=11)).isoformat()}
    await _tick(3, intake=True)
    row, = await _events()
    assert row["state"] == "queued" and row["failures"] == 0 and "лимита подписки" in row["trace"][-1]["message"]
    await store.save({**row, "due": None})
    await _tick(3)
    row, = await _events()
    assert row["state"] == "done" and len(broker.posts) == 2
    assert (await review_memory.seen("tx:1"))["outcome"] == "done"



async def test_legacy_closed_answer_reconsidered_once_by_actual_engine(sqlite_db, monkeypatch, broker):
    from dashboard.console.financier import event_outcome
    from dashboard.console.inbox import clarifications

    await _seed(sqlite_db, project="personal", money=False)
    assert await _review() == ((1, 0), set())
    assert (await clarifications.answer(81, {"answer": "Да, я оплатил тестовую услугу 25 USD"}))["accepted"]
    original = await _body(sqlite_db, "inbox_clarification")
    real_settle = event_outcome.settle

    async def old_settle(db, row, policy, reason):
        return {"decision": "clarify", "reason": reason, "waiting": await event_outcome.ask(db, row, reason)}

    # The old production path first actually consumes the answer, then incorrectly
    # stores clarify even though the question is already answered.
    monkeypatch.setattr(event_outcome, "settle", old_settle)
    broker.replies = ['{"decision":"clarify","reason":"Какая операция подтверждена?"}', INCLUDE]
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert (await _body(sqlite_db))["waiting"] is False
    assert len(broker.posts) == 1
    monkeypatch.setattr(event_outcome, "settle", real_settle)

    assert await _review() == ((0, 0), {81})
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert len(broker.posts) == 2
    assert "Да, я оплатил тестовую услугу 25 USD" in str(broker.posts[-1])
    assert (await _body(sqlite_db))["decision"] == "include"
    assert await _review() == ((0, 0), set())
    await _tick(2)
    assert len(broker.posts) == 2
    assert await _body(sqlite_db, "inbox_clarification") == original
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]



@pytest.mark.parametrize("suggested", ["personal", "veranda", None, "itstep", "not-configured"])
async def test_answered_unplaced_finance_uses_one_scoped_route_then_actual_policy(sqlite_db, broker, suggested):
    from vera_shared.inbox.clarification import answer_clarification
    from vera_shared.inbox.policy import EVENT_KIND
    from vera_shared.pult_bridge import VIA_MCP

    await _seed(sqlite_db, project="other", money=False)
    assert await _review() == ((1, 0), set())
    token = VIA_MCP.set(True)
    try:
        async with sqlite_db() as db:
            answer = "Это Веранда, подтверждённого платежа нет" if suggested == "veranda" else "Это личное, подтверждённого платежа нет"
            assert await answer_clarification(db, 81, answer, by="dot")
    finally:
        VIA_MCP.reset(token)
    original = await _body(sqlite_db, "inbox_clarification")
    assert original["status"] == "answered" and original["via_mcp"]
    assert await _body(sqlite_db, EVENT_KIND) is None
    now = await event_review.handover(81)
    assert now.routing and not now.policy.allowed
    # Exercise the old actual settle path with the already-answered project question,
    # as it was persisted before the route repair. No manual decision/revision flags.
    assert await event_review.save(now.row, now.policy, now.previous,
                                   ("clarify", "К какому проекту отнести финансовое событие?"))
    assert (await _body(sqlite_db))["closed_question_reviewed"]
    assert (await event_queue.progress())["left_reasons"] == {"project_route_pending": 1}
    broker.replies = [json.dumps({"project": suggested}), '{"decision":"exclude","reason":"Платёж не подтверждён"}']
    assert await _review() == ((0, 0), {81})
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert len(broker.posts) == 1
    assert "agent_answer" in str(broker.posts[-1]) and answer in str(broker.posts[-1])
    routed = await _body(sqlite_db)
    assert routed["project_route"]["source"] == "completed_answer"
    assert routed["project_route"]["answer_kind"] == "agent"
    now = await event_review.handover(81)
    if suggested in ("personal", "veranda"):
        assert now.row["project"] == suggested and now.policy.allowed and not now.routing
        assert now.policy.agent == "finance"
        assert await _review() == ((0, 0), {81})
        await _tick(2)
        assert len(broker.posts) == 2
        result = await _body(sqlite_db)
        assert result["decision"] == "exclude" and result["policy"]["project"] == suggested
        assert result["project_route"] == routed["project_route"]
        assert (await event_queue.progress())["done"] == 1
    else:
        assert now.row["project"] is None and not now.policy.allowed and not now.routing
        assert routed["project_route"]["project"] is None
        assert routed["decision"] == "clarify" and routed["waiting"] is False
        assert (await event_queue.progress())["left_reasons"] == {"question_unavailable": 1}
    count = len(broker.posts)
    assert await _review() == ((0, 0), set())
    await _tick(2)
    assert len(broker.posts) == count
    assert await _body(sqlite_db, "inbox_clarification") == original
    assert await _body(sqlite_db, EVENT_KIND) is None
    assert await sql(sqlite_db, "SELECT project FROM events WHERE id=81") == [("other",)]
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]

    # Authenticated owner can replace the agent answer, and their verified canonical
    # binding wins over this review-local selection. The old route is not reused.
    async with sqlite_db() as db:
        assert await answer_clarification(db, 81, "Семья", by="owner")
    fresh = await event_review.handover(81)
    assert fresh.row["project"] == "family" and fresh.policy.allowed and not fresh.routing
    assert await _review() == ((0, 0), {81})



async def test_denied_selected_project_resumes_only_after_changed_valid_policy(sqlite_db, monkeypatch, broker):
    from vera_shared.inbox.clarification import answer_clarification
    from vera_shared.inbox.policy import EVENT_KIND, Policy, load_policy
    from vera_shared.pult_bridge import VIA_MCP

    await _seed(sqlite_db, project="other", money=False)
    assert await _review() == ((1, 0), set())
    token = VIA_MCP.set(True)
    try:
        async with sqlite_db() as db:
            assert await answer_clarification(db, 81, "Это личное", by="dot")
    finally:
        VIA_MCP.reset(token)
    version = ""

    async def selected_policy(project, role, session=None, **kwargs):
        if project == "personal" and role == "finance":
            return Policy(project, role, version, "fixture agent rules")
        return await load_policy(project, role, session, **kwargs)

    monkeypatch.setattr(event_review, "load_policy", selected_policy)
    monkeypatch.setattr(event_queue, "load_policy", selected_policy)
    broker.replies = ['{"project":"personal"}', '{"decision":"exclude","reason":"Нет факта оплаты"}', INCLUDE]
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    route = (await _body(sqlite_db))["project_route"]
    assert route["project"] is None and route["denied_project"] == "personal"
    assert (await event_queue.progress())["left_reasons"] == {"question_unavailable": 1}
    assert await _review() == ((0, 0), set()) and len(broker.posts) == 1

    version = "fixture policy v1"
    now = await event_review.handover(81)
    assert now.row["project"] == "personal" and now.policy.allowed and not now.routing
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    result = await _body(sqlite_db)
    assert result["decision"] == "exclude" and result["project_route"]["project"] == "personal"
    assert "denied_policy" not in result["project_route"] and len(broker.posts) == 2
    assert "fixture policy v1" in str(broker.posts[-1])

    # A changed policy re-reviews the finance outcome, not the already selected project.
    version = "fixture policy v2"
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert len(broker.posts) == 3 and "fixture policy v2" in str(broker.posts[-1])
    assert (await _body(sqlite_db))["decision"] == "include"
    assert await _review() == ((0, 0), set())
    assert await _body(sqlite_db, EVENT_KIND) is None
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]


async def test_inferred_veranda_receipt_remains_actual_finance_review_not_verified_report(sqlite_db, monkeypatch, broker):
    from dashboard.console.financier import event_outcome
    from vera_shared.inbox.clarification import answer_clarification
    from vera_shared.inbox.policy import EVENT_KIND
    from vera_shared.pult_bridge import VIA_MCP

    await _seed(sqlite_db, project="other", money=True)
    assert await _review() == ((1, 0), set())
    token = VIA_MCP.set(True)
    try:
        async with sqlite_db() as db:
            assert await answer_clarification(db, 81, "Чек проекта Веранда, личная оплата не подтверждена", by="dot")
    finally:
        VIA_MCP.reset(token)
    original = await _body(sqlite_db, "inbox_clarification")
    broker.replies = ['{"project":"veranda"}', '{"decision":"clarify","reason":"Нет подтверждения личной оплаты"}']
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    now = await event_review.handover(81)
    assert now.row["project"] == "veranda" and now.policy.allowed and not now.row["business"]
    assert now.row["money"] and now.row["tx_id"] is None
    assert not now.row.get("operation")
    staff, dropped = AsyncMock(side_effect=AssertionError("not a verified report")), AsyncMock(side_effect=AssertionError("no report closure"))
    monkeypatch.setattr(event_outcome, "staff_report", staff)
    monkeypatch.setattr(event_outcome, "dropped", dropped)
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert len(broker.posts) == 2 and "project instruction" in str(broker.posts[-1])
    assert "50" in str(broker.posts[-1])
    result = await _body(sqlite_db)
    assert result["decision"] == "clarify" and result["waiting"] is False
    assert result["policy"]["project"] == "veranda" and result["closed_question_reviewed"]
    assert not result.get("operation")
    assert (await event_queue.progress())["left_reasons"] == {"question_unavailable": 1}
    assert await _review() == ((0, 0), set())
    staff.assert_not_awaited()
    dropped.assert_not_awaited()
    assert await _body(sqlite_db, "inbox_clarification") == original
    assert await _body(sqlite_db, EVENT_KIND) is None
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_transactions") == [(0,)]


@pytest.mark.parametrize("linked", [True, False])
async def test_answered_finance_evidence_navigation_is_bounded(sqlite_db, broker, linked):
    from dashboard.console.inbox import clarifications

    await _seed(sqlite_db, project="personal", money=False)
    # Actual pre-existing owner record with or without a canonical source link.
    await sql(sqlite_db, """CREATE TABLE fin_obligations (
        id INTEGER PRIMARY KEY, direction TEXT, kind TEXT, title TEXT, currency TEXT,
        total_amount NUMERIC, remaining_amount NUMERIC, status TEXT, terms TEXT,
        scope_ref TEXT, source TEXT
    )""")
    await sql(sqlite_db, "CREATE TABLE fin_obligation_sources (obligation_id INTEGER, event_id INTEGER)")
    await sql(sqlite_db, """INSERT INTO fin_obligations VALUES
        (41, 'owed_to_me', 'debt', 'Fixture debt', 'USD', 25, 25, 'active', 'Fixture terms', 'manual:self', 'owner'),
        (42, 'owed_to_me', 'debt', 'Fixture debt', 'USD', 25, 25, 'active', 'Foreign scope', 'foreign', 'owner')""")
    if linked:
        await sql(sqlite_db, "INSERT INTO fin_obligation_sources VALUES (41, 81)")
    assert await _review() == ((1, 0), set())
    assert (await clarifications.answer(81, {"answer": "Fixture debt already recorded"}))["accepted"]
    original = await _body(sqlite_db, "inbox_clarification")
    broker.replies = ['{"decision":"clarify","reason":"Проверить основание"}',
                      '{"tool":"obligation.find","args":{"query":"Fixture debt"}}',
                      '{"decision":"exclude","reason":"Уже учтено","evidence":"obligation:41"}']
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert (await _body(sqlite_db))["closed_question_reviewed"]
    assert (await event_review.handover(81)).evidence
    assert await _review() == ((0, 0), {81})
    assert await _review() == ((0, 0), {81})
    await _tick(6)
    result = await _body(sqlite_db)
    assert result["decision"] == ("exclude" if linked else "clarify")
    assert result["evidence_pass"]["status"] == ("confirmed" if linked else "candidate")
    assert result["evidence_pass"]["confirmed"] == ("obligation:41" if linked else None)
    assert "Fixture debt" not in str(result)
    assert "Foreign scope" not in str(broker.posts)
    assert len(broker.posts) == 3
    assert await _review() == ((0, 0), set())
    await _tick(2)
    assert len(broker.posts) == 3
    assert await _body(sqlite_db, "inbox_clarification") == original
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]
    assert await sql(sqlite_db, "SELECT remaining_amount FROM fin_obligations ORDER BY id") == [(25,), (25,)]


async def test_answered_finance_evidence_navigation_denies_business_and_write(sqlite_db, broker, monkeypatch):
    from dashboard.console.financier import event_evidence
    from vera_shared.inbox.policy import Policy

    forbidden = AsyncMock(side_effect=AssertionError("cross-scope read"))
    monkeypatch.setattr(event_evidence.deps_plan, "evidence_obligations", forbidden)
    monkeypatch.setattr(event_evidence.deps_ledger, "transactions", forbidden)
    row = {"event_id": 81, "project": "veranda", "terminal_question": "answered"}
    policy = Policy("veranda", "finance", "fixture", "fixture")
    assert await event_evidence.lookup(row, policy, CTX, {"tool": "obligation.find", "args": {"query": "Fixture"}}) == {"status": "denied"}
    assert await event_evidence.lookup(row, policy, CTX, {"tool": "tx.search_fact", "args": {"fact": "fixture", "counterparty": "Fixture"}}) == {"status": "denied"}
    assert await event_evidence.lookup(row, policy, CTX, {"tool": "tx.candidate", "args": {}}) == {"status": "denied"}
    forbidden.assert_not_awaited()
    await _seed(sqlite_db, project="personal", money=False)
    from dashboard.console.inbox import clarifications

    assert await _review() == ((1, 0), set())
    assert (await clarifications.answer(81, {"answer": "Fixture debt already recorded"}))["accepted"]
    broker.replies = ['{"decision":"clarify","reason":"Проверить основание"}',
                      '{"tool":"tx.record","args":{"kind":"expense"}}']
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert await _review() == ((0, 0), {81})
    await _tick(4)
    result = await _body(sqlite_db)
    assert result["decision"] == "clarify" and result["evidence_pass"]["status"] == "invalid"
    assert len(broker.posts) == 2 and await _review() == ((0, 0), set())
    forbidden.assert_not_awaited()


async def test_answered_finance_prior_receipt_is_only_a_candidate(sqlite_db, broker):
    from dashboard.console.inbox import clarifications

    await _seed(sqlite_db, project="personal", money=False)
    await sql(sqlite_db, "INSERT INTO fin_accounts VALUES (1, 'Mine', 'USD', 'mono:k1'), (2, 'Foreign', 'USD', 'mono:k2')")
    await sql(sqlite_db, """INSERT INTO fin_transactions VALUES
        (41, 1, 'statement', '2026-12-19 10:00:00', '2026-12-19', 25, 'USD', 'Fixture sender', 'Known loan'),
        (42, 2, 'statement', '2026-12-19 10:00:00', '2026-12-19', 25, 'USD', 'Fixture sender', 'Foreign payment')""")
    from vera_shared.db.models import EventRow

    async with sqlite_db() as db:
        db.add(EventRow(id=82, source="telegram", source_event_id="82", occurred_at=NOW,
                        project="personal", content_text="Private old receipt", triage_status="done", metadata_={}))
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (41, 82, 'receipt', 1, 'owner')")
    assert await _review() == ((1, 0), set())
    assert (await clarifications.answer(81, {"answer": "Fixture sender, 25 USD, 2026-12-19"}))["accepted"]
    broker.replies = ['{"decision":"clarify","reason":"Проверить основание"}',
        '{"tool":"tx.search","args":{"counterparty":"Fixture sender","amount":"25","currency":"USD","day":"2026-12-19"}}',
        '{"decision":"exclude","reason":"Совпало","evidence":"tx:41"}']
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    assert await _review() == ((0, 0), {81})
    await _tick(6)
    result = await _body(sqlite_db)
    assert result["decision"] == "clarify" and result["evidence_pass"]["status"] == "candidate"
    assert "prior_receipt_exists" in str(broker.posts[-1]) and "Known loan" in str(broker.posts[-1])
    assert "Private old receipt" not in str(broker.posts) and "Foreign payment" not in str(broker.posts)
    assert await sql(sqlite_db, "SELECT tx_id,event_id FROM fin_tx_links") == [(41, 82)]
    assert await _review() == ((0, 0), set()) and len(broker.posts) == 3


async def test_answered_finance_uses_typed_event_money_for_candidate_not_natural_date_invention(sqlite_db, broker):
    from dashboard.console.financier import event_evidence
    from dashboard.console.inbox import clarifications
    from vera_shared.db.models_money import EventMoneyRow

    await _seed(sqlite_db, project="personal", money=False)
    await sql(sqlite_db, "INSERT INTO fin_accounts VALUES (1, 'Mine', 'USD', 'mono:k1'), (2, 'Foreign', 'USD', 'mono:k2')")
    await sql(sqlite_db, """INSERT INTO fin_transactions VALUES
        (41, 1, 'statement', '2026-12-19 10:00:00', '2026-12-19', 25, 'USD', 'Fixture sender', 'Known loan'),
        (42, 2, 'statement', '2026-12-19 10:00:00', '2026-12-19', 25, 'USD', 'Fixture sender', 'Foreign payment')""")
    assert await _review() == ((1, 0), set())
    assert (await clarifications.answer(81, {"answer": "Fixture sender, двадцать пять долларов, девятнадцатого декабря"}))["accepted"]
    original = await _body(sqlite_db, "inbox_clarification")
    async with sqlite_db() as db:
        db.add(EventMoneyRow(event_id=81, amount=25, currency="USD", origin="attachment",
                             occurred_at=datetime(2026, 12, 19, 10), excerpt="Synthetic private excerpt"))
    broker.replies = ['{"decision":"clarify","reason":"Проверить основание"}']
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    now = await event_review.handover(81)
    fact, = event_evidence.facts(now.row)
    assert fact["event_day"] == "2026-12-19" and fact["origin"] == "attachment"
    assert not event_evidence.facts({**now.row, "money": [{**now.row["money"][0], "event_id": 82}]})
    assert not event_evidence.facts({**now.row, "money": [{**now.row["money"][0], "occurred_at": "not typed"}]})
    assert not event_evidence.facts({**now.row, "money": [{**now.row["money"][0], "amount": "NaN"}]})
    candidate = await event_evidence.lookup({**now.row, "operation": 41}, now.policy, CTX, {"tool": "tx.candidate", "args": {}})
    assert candidate["status"] == "candidate" and candidate["confirmed"] is None
    assert (await event_evidence.lookup({**now.row, "operation": 42}, now.policy, CTX,
        {"tool": "tx.candidate", "args": {}}))["status"] == "not_found"
    # Reproduce the actual contradiction: literal ISO isn't present in the answer.
    assert await event_evidence.lookup(now.row, now.policy, CTX, {"tool": "tx.search", "args": {
        "counterparty": "Fixture sender", "amount": "25", "currency": "USD", "day": "2026-12-19"}}) == {"status": "invalid"}
    for args in [
        {"fact": "not-this-event", "counterparty": "Fixture sender"},
        {"fact": fact["key"], "counterparty": "Someone else"},
        {"fact": fact["key"], "counterparty": "Fixture sender", "day": "2026-12-18"},
        {"fact": fact["key"], "counterparty": "Fixture sender", "amount": "999"},
        {"fact": fact["key"], "counterparty": "Fixture sender", "currency": "EUR"},
    ]:
        assert await event_evidence.lookup(now.row, now.policy, CTX, {"tool": "tx.search_fact", "args": args}) == {"status": "invalid"}
    # Only the new exact job can run the new contract, never a leftover v1 job.
    queued = {"data": {"payload": {"event_id": 81, "backlog": False}}}
    assert isinstance(await engine_role._prepare_event(queued, CTX), roles.Done)
    broker.replies = [json.dumps({"tool": "tx.search_fact", "args": {"fact": fact["key"], "counterparty": "Fixture sender"}}),
                      '{"decision":"exclude","reason":"Совпало","evidence":"tx:41"}']
    assert await _review() == ((0, 0), {81})
    assert await _review() == ((0, 0), {81})
    await _tick(6)
    result = await _body(sqlite_db)
    receipt = result["evidence_pass"]
    assert result["decision"] == "clarify" and receipt["status"] == "candidate" and receipt["confirmed"] is None
    assert receipt["provenance"] == {"source": "event_money", "key": fact["key"], "date_kind": "event_occurrence_day"}
    assert "Synthetic private excerpt" not in str(broker.posts) and "Foreign payment" not in str(broker.posts)
    assert await _body(sqlite_db, "inbox_clarification") == original
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_transactions") == [(2,)]
    assert await _review() == ((0, 0), set()) and len(broker.posts) == 3


async def test_v2_eligibility_does_not_replay_old_candidate_or_failure_without_source():
    from dashboard.console.financier import event_evidence
    from vera_shared.inbox.policy import Policy

    row = {"event_id": 1, "project": "personal", "terminal_question": "answered", "revision": "fixture"}
    policy = Policy("personal", "finance", "fixture", "fixture")
    previous = {"decision": "clarify", "closed_question_reviewed": True, "revision": "fixture", "policy": policy.receipt,
                "evidence_pass": {"input": suggestions.fingerprint("event-evidence-v1", "fixture", policy.receipt), "status": "invalid"}}
    assert not event_evidence.pending(row, policy, previous)
    typed = {**row, "money": [{"event_id": 1, "amount": 25, "currency": "USD", "origin": "text", "occurred_at": NOW}]}
    assert event_evidence.pending(typed, policy, previous)
    assert not event_evidence.pending(typed, policy, {**previous, "evidence_pass": {**previous["evidence_pass"], "status": "candidate"}})
    assert not event_evidence.pending(typed, policy, {**previous, "evidence_pass": {"input": event_evidence.input_key(typed, policy), "status": "invalid"}})
    assert not event_evidence.pending({**typed, "project": "veranda"}, Policy("veranda", "finance", "fixture", "fixture"), previous)


async def test_legacy_settled_debt_from_distinct_bank_source_is_candidate_only(sqlite_db, broker, monkeypatch):
    from dashboard.console.finance import bidv, ledger, letter_extract
    from dashboard.console.financier import event_evidence, legacy_evidence
    from dashboard.console.inbox import clarifications
    from dashboard.console.studio_team import state as st
    from test_finance_bidv import BETWEEN, SENDER, transfer
    from vera_shared.db.models import EventRow
    from vera_shared.db.models_inbox import InboxItemRow

    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["telegram","fixture-chat"],["gmail","fixture"]]')
    await _seed(sqlite_db, project="other", money=False)
    opened = datetime(2026, 12, 17, 5)
    body = transfer(at="17/12/2026 12:00:00", source="MINE1", target="OUTSIDE1", to="TEST RECIPIENT")
    own = bidv.fingerprint("fixture", "MINE1")
    original = {"id": 82, "source": "gmail", "project": "veranda", "account": "fixture", "at": opened,
                "meta": {"subject": BETWEEN, "from": SENDER}, "content": body, "triage": {}}
    bank, = letter_extract.extract(original, set(), frozenset({own}))
    async with sqlite_db() as db:
        current = await db.get(EventRow, 81)
        current.account = "fixture-chat"
        current.content_text = "--- recognized photo ---\nSuccessful transfer 250 000 VND; sender TEST RECIPIENT; 19 December 2026."
        current.metadata_ = {"media_kind": "photo", "direction": "received"}
        # The existing admitted Finance handoff, not a change of the stored original project.
        receipt = await db.get(InboxItemRow, 1)
        receipt.kv_receipt = {"project": "personal"}
        db.add(EventRow(id=82, source="gmail", account="fixture", source_event_id="original", project="veranda",
                        occurred_at=opened, triage_status="done", content_text=body, metadata_=original["meta"]))
    record = {**ledger.Record(rev=0, kind="receivable", day=date(2026, 12, 17), settled=date(2026, 12, 19),
                     title="Original loan", account="BIDV", amount="250000.00", currency="VND").clean(),
              "source": bank["source"], "proof": bank["proof"], "account_key": own}
    await st.edit(ledger.STORE, bank["id"], 0, record)
    before = await st.require(ledger.STORE, bank["id"])
    # Explicitly foreign record never appears even if every monetary field matches.
    await st.edit(ledger.STORE, "evt-83-0", 0, {**record, "payer": "other", "title": "Foreign loan"})
    assert await _review() == ((1, 0), set())
    assert (await clarifications.answer(81, {"answer": "Тест вернул 250 000 VND девятнадцатого декабря"}))["accepted"]
    broker.replies = ['{"decision":"clarify","reason":"Проверить основание"}']
    assert await _review() == ((0, 0), {81})
    await _tick(2)
    now = await event_review.handover(81)
    assert now.evidence and now.row["money"] == [] and now.row["tx_id"] is None and not now.row.get("operation")
    fact, = now.row["legacy_answer_facts"]
    assert fact["currency"] == "VND" and Decimal(fact["amount"]) == Decimal("250000")
    choice = {"tool": "legacy.find", "args": {"fact": fact["key"]}}
    probe = await event_evidence.lookup(now.row, now.policy, CTX, choice)
    assert probe["status"] == "candidate" and probe["confirmed"] is None
    candidate, = probe["rows"]
    assert candidate["settled_on"] == "2026-12-19" and candidate["source_event"] == 82
    assert candidate["issuer_proof_verified"] and candidate["full_party_in_current_source"] and not candidate["current_event_link"]
    assert await event_evidence.lookup(now.row, now.policy, CTX, {"tool": "legacy.find", "args": {"fact": "foreign-key"}}) == {"status": "invalid"}
    assert (await legacy_evidence.lookup("Test paid 250 000 VND", fact))["status"] == "not_found"
    assert (await legacy_evidence.lookup("TEST RECIPIENT paid 250 001 VND", fact))["status"] == "not_found"
    assert legacy_evidence.current_context({"source": "telegram", "account": "fixture-chat", "status": "done", "meta": {}, "content": "test"}, "veranda", set()) is None
    prior = {**now.previous, "evidence_pass": {"input": suggestions.fingerprint("event-evidence-v1", now.row["revision"], now.policy.receipt), "status": "invalid"}}
    assert event_evidence.pending(now.row, now.policy, prior)
    assert not event_evidence.pending({**now.row, "legacy_answer_facts": []}, now.policy, prior)
    broker.replies = [json.dumps(choice), '{"decision":"exclude","reason":"Уже учтено","evidence":"legacy:evt-82-0"}']
    assert await _review() == ((0, 0), {81})
    assert await _review() == ((0, 0), {81})
    await _tick(6)
    result = await _body(sqlite_db)
    assert result["decision"] == "clarify" and result["evidence_pass"]["status"] == "candidate"
    assert result["evidence_pass"]["provenance"]["candidates"] == [{"id": bank["id"], "source_event": 82,
        "settled_on": "2026-12-19", "issuer_proof_verified": True, "current_event_link": False}]
    assert "legacy_context" not in result and "legacy_answer_facts" not in result
    assert "TEST RECIPIENT" not in str(broker.posts) and "Foreign loan" not in str(broker.posts)
    assert await st.require(ledger.STORE, bank["id"]) == before
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_transactions") == [(0,)]
    assert await _review() == ((0, 0), set()) and len(broker.posts) == 3
