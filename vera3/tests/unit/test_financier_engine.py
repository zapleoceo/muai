"""The Financier as an engine role: the real engine over SQLite, only Broker HTTP is replaced."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from dashboard.console import studio_broker
from dashboard.console.department import role_worker, roles, store, worker
from dashboard.console.financier import (
    agent,
    backlog_answers,
    card,
    engine_role,
    event_review,
    minimal,
    passes,
    resume,
    review_memory,
    runs,
    service,
    suggestions,
)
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
    monkeypatch.setenv("FINANCIER_ENGINE", "on")
    monkeypatch.setenv("FINANCIER_NIGHT_HOUR", str((datetime.now(service.ZONE).hour + 12) % 24))
    monkeypatch.setattr(passes, "utc_naive_now", lambda: NOW)

    async def context(_now):
        return replace(CTX, texts=True)

    async def refs():
        return REFS

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("the old pass called the model")

    monkeypatch.setattr(service.schema, "_checked", True)  # таблиц здесь меньше, чем на проде
    monkeypatch.setattr(service, "context", context)
    monkeypatch.setattr(service.scope, "confirmed_refs", refs)
    monkeypatch.setattr(agent, "chat_async_via_broker", forbidden)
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


async def _written(db):
    return await sql(db, "SELECT kind, tx_id FROM financier_suggestions ORDER BY id")


async def test_a_question_is_written_once_with_the_end_of_the_review(sqlite_db, monkeypatch, broker):
    f7 = await _one_operation(sqlite_db, monkeypatch)
    f7.feed.clear()  # объяснение по плану и вопрос рядом не стоят
    broker.replies = [QUESTION, DONE]
    await _tick(2, intake=True)
    assert len(broker.posts) == 1 and ("question", 1) not in await _written(sqlite_db)
    await _tick(3)
    assert (await _written(sqlite_db)).count(("question", 1)) == 1
    assert (await review_memory.seen("tx:1"))["outcome"] == "done"
    assert (await review_memory.seen("tx:1"))["fingerprint"].startswith("m")
    await _tick(3, intake=True)
    assert len(await _events()) == 1 and len(broker.posts) == 2
    assert await runs.last_value("daily", "cursor") == 1
    assert (await card.financier_card(NOW)).model == engine_role.MODELS[0]
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]


async def test_the_request_has_one_instruction_and_no_paid_or_private_fields(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = [DONE]
    await _tick(2, intake=True)
    post, = broker.posts
    system = post["messages"][0]["content"]
    assert system.count(TEMPLATES["finance"]) == 1 and "owner.ask" in system
    assert (post["queue"], post["workflow"], post["max_tokens"]) == ("agent.office.finance", "financier", 800)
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
    await suggestions.ask_owner(1, {"question": "Прежний"})
    await sql(sqlite_db, "UPDATE financier_suggestions SET status='rejected'")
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


async def test_unusable_answers_stop_after_the_same_three_attempts(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = ["мусор"] * 9
    for _ in range(6):
        await _tick(3, intake=True)
    assert len(broker.posts) == review_memory.MAX_ATTEMPTS == len(await _events())
    assert await runs.last_value("daily", "cursor") == 1


async def test_failed_model_calls_stop_with_the_reason(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = [None] * 9
    for _ in range(6):
        await _tick(2, intake=True)
        for row in await store.rows(states=worker.ACTIVE):
            await store.save({**row, "due": None})
        await _tick()
    events = await _events()
    assert len(broker.posts) == review_memory.MAX_ATTEMPTS == len(events)
    assert all("Брокер не завершил запрос" in row["error"] for row in events)
    assert {row["state"] for row in events} == {"failed"}


async def test_a_write_that_never_succeeds_stops_too(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)

    async def fails(*_args):
        raise RuntimeError("database")

    monkeypatch.setattr(review_memory, "remember_receipts", fails)
    broker.replies = [DONE]
    await _tick(2, intake=True)
    for _ in range(review_memory.MAX_ATTEMPTS):
        row, = await _events()
        await store.save({**row, "due": None})
        await _tick()
    row, = await _events()
    assert row["state"] == "failed" and "RuntimeError" in row["error"] and len(broker.posts) == 1
    assert (await review_memory.seen("tx:1"))["attempts"] == 1


async def _engine_tables(db):
    return json.dumps([[str(v) for v in row] for table in ("runs", "steps", "calls")
                       for row in await sql(db, f"SELECT * FROM department_{table}")])


NAMED = '{"tool":"owner.ask","args":{"question":"Is SIM client 777.125 a salary?"}}'


@pytest.mark.parametrize("last", ['{"done":{"summary":"SIM client paid 777.125"}}', "SIM client 777.125"])
async def test_a_finished_operation_leaves_no_names_or_sums(sqlite_db, monkeypatch, broker, last):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = [NAMED, last]
    await _tick(3, intake=True)
    assert "SIM client" in await _engine_tables(sqlite_db)
    await _tick()
    row, = await _events()
    assert row["state"] in ("done", "failed") and row["actions"] == [] and "memo" not in row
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
        for row in await store.rows(states=worker.ACTIVE):
            await store.save({**row, "due": None})
    told = json.dumps([[row["trace"], row.get("error"), row.get("answer")] for row in await _events()])
    runs_ = json.dumps([str(row) for row in await sql(sqlite_db, "SELECT * FROM financier_runs")])
    for word in ("SIM client", "777.125"):
        assert word not in told and word not in caplog.text and word not in runs_
    assert "HTTPException" in told + caplog.text


async def test_a_finished_handoff_leaves_no_reason(sqlite_db, broker):
    await _seed(sqlite_db)
    broker.replies = ['{"decision":"include","reason":"Ivan paid 777.125"}']
    await event_review.review_events(CTX, service._ask("chat:fast", "financier"), 5)
    await _tick(2)
    stored = await _engine_tables(sqlite_db)
    assert "Ivan" not in stored and "777.125" not in stored
    assert (await _body(sqlite_db))["reason"] .startswith("Ivan paid")


async def test_a_step_limit_is_kept(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    broker.replies = ['{"tool":"tx.get","args":{}}'] * 9
    await _tick(2 * agent.MAX_STEPS, intake=True)
    assert len(broker.posts) == agent.MAX_STEPS
    assert (await review_memory.seen("tx:1"))["outcome"] == "error"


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
    waiting = set()
    ask = service._ask("chat:fast", "financier")
    assert await event_review.review_events(CTX, ask, 5, waiting) == (0, 0) and waiting == {81}
    await _tick(2)
    assert (await _body(sqlite_db))["decision"] == "include"
    assert await event_review.review_events(CTX, ask, 5) == (0, 0)
    assert len(await _events()) == len(broker.posts) == 1
    assert "secret" not in json.dumps(broker.posts)


async def test_a_retried_handoff_goes_to_the_subscription_first(sqlite_db, broker):
    await _seed(sqlite_db)
    for _ in range(review_memory.MAX_ATTEMPTS):
        now = await event_review.handover(81)
        await event_review.save(now.row, now.policy, now.previous, None)
    old = {**(await _body(sqlite_db)), "at": (NOW - timedelta(days=30)).isoformat()}
    async with sqlite_db() as s:
        await repo.upsert(s, event_review.KIND, "81", old)
    assert await event_review.review_events(CTX, service._ask("chat:fast", "financier"), 5) == (0, 0)
    assert await _events() == []
    broker.replies = [INCLUDE]
    await event_review.review_events(CTX, service._ask("chat:fast", resume.BACKLOG), 5, retry=True)
    await _tick(2)
    assert [post["key_tier"] for post in broker.posts] == ["subscription"]
    assert (await _body(sqlite_db))["decision"] == "include"


async def test_old_and_new_operations_use_the_subscription_and_never_a_paid_key(broker):
    for backlog in (True, False):
        request = engine_role._request({"backlog": backlog}, [{"role": "user", "content": "x"}], {})
        post = await role_worker.payload(engine_role.ROLE, {"priority": "batch"}, request, "t")
        assert post["key_tier"] == "subscription" and post["subscription_models"] == list(engine_role.MODELS)


async def test_the_engine_refuses_a_paid_key():
    request = roles.Request([{"role": "user", "content": "x"}], {"key_tier": "paid"})
    with pytest.raises(ValueError, match="paid"):
        await role_worker.payload(engine_role.ROLE, {"priority": "batch"}, request, "t")


async def test_the_dashboard_registers_the_role_switched_off(monkeypatch):
    from dashboard import app  # noqa: F401 — registration happens on import

    monkeypatch.delenv("FINANCIER_ENGINE", raising=False)
    monkeypatch.setenv("FINANCIER", "on")
    assert roles.ROLES["finance"] is engine_role.ROLE and not engine_role.ROLE.enabled()


async def test_changed_handoff_drops_the_old_decision(sqlite_db, broker):
    await _seed(sqlite_db)
    ask = service._ask("chat:fast", "financier")

    async def changed():
        await sql(sqlite_db, "UPDATE event_money SET amount=70")

    broker.replies, broker.before_answer = [INCLUDE, INCLUDE], changed
    await event_review.review_events(CTX, ask, 5)
    await _tick(2)
    assert not await _body(sqlite_db)
    await event_review.review_events(CTX, ask, 5)
    await _tick(2)
    assert (await _body(sqlite_db))["decision"] == "include" and len(broker.posts) == 2


async def test_only_one_executor_works(sqlite_db, monkeypatch, broker):
    await _one_operation(sqlite_db, monkeypatch)
    assert await service.tick(datetime.now(UTC)) == []
    await service.cycle(datetime.now(UTC))
    monkeypatch.setenv("FINANCIER_ENGINE", "off")
    await _tick(2, intake=True)
    assert (await _events())[0]["state"] == "queued" and not broker.posts


async def test_unfinished_work_moves_both_ways(sqlite_db, monkeypatch, broker):
    """An operation older than the daily window: only the marks of the previous executor can lead to it."""
    await _one_operation(sqlite_db, monkeypatch)
    monkeypatch.setattr(passes, "utc_naive_now", lambda: NOW + timedelta(days=5))
    async with sqlite_db() as s:
        await repo.upsert(s, resume.KIND, "tx:1", {"steps": [{"id": 51}], "workflow": "financier"})
    await service.cycle(datetime.now(UTC))
    async with sqlite_db() as s:
        assert await repo.get_body(s, resume.KIND, "tx:1", lock=False) is None
    assert len(await _events()) == 1 and await resume.pending_transactions() == [1]

    monkeypatch.setenv("FINANCIER_ENGINE", "off")

    async def ask(_messages):
        return DONE, {"model": "old"}

    monkeypatch.setattr(service.agent, "broker_ask", lambda *_: _Old(ask))
    assert await service.tick(datetime.now(UTC)) == ["daily"]
    assert (await review_memory.seen("tx:1"))["outcome"] == "done" and await resume.pending_transactions() == []

    monkeypatch.setenv("FINANCIER_ENGINE", "on")
    await _tick(2, intake=True)
    assert (await _events())[0]["state"] == "done" and not broker.posts


class _Old(resume.Broker):
    def __init__(self, reply):
        super().__init__(self._send, "chat:fast", "financier")
        self.reply = reply

    async def _send(self, **options):
        return await self.reply(options["messages"])


async def test_backlog_keeps_its_workflow_and_remembers_the_group(sqlite_db, monkeypatch, broker):
    monkeypatch.setenv("FINANCIER_BACKLOG", "on")
    await _one_operation(sqlite_db, monkeypatch)
    await sql(sqlite_db, "DELETE FROM event_money")
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["telegram","me"]]')
    monkeypatch.setattr(engine_role.review_assess, "plan_item_for", lambda *_: None)
    tx, = await passes.deps_ledger.transactions(REFS, tx_id=1)
    group = engine_role.account_group(tx)
    policy = await engine_role.review_assess.finance_policy()
    found = await engine_role.review_assess.assess(tx, CTX)
    gate = engine_role.review.Gate(1)

    async def similar(_refs, _tx):
        return {"count": 1, "tx_ids": [1], "first_day": TODAY}

    monkeypatch.setattr(backlog_answers, "similar", similar)
    with pytest.raises(resume.Deferred):
        await engine_role.review.review_tx(tx, CTX, service._ask("chat:fast", resume.BACKLOG), gate)
    assert not found.evidence and gate.busy == {group}
    assert await resume.pending_transactions(resume.BACKLOG) == [1] and await resume.pending_transactions() == []
    broker.replies = ['{"tool":"tx.get","args":{}}', DONE]
    await _tick(4)
    assert [(post["key_tier"], post["workflow"]) for post in broker.posts] == [("subscription", resume.BACKLOG)] * 2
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
    ctx = replace(CTX, texts=True)
    tx, = await passes.deps_ledger.transactions(REFS, tx_id=1)
    ask = service._ask("chat:fast", "financier")
    with pytest.raises(resume.Deferred):
        await engine_role.review.review_tx(tx, ctx, ask)
    await _tick(3)
    assert (await engine_role.review.review_tx(tx, ctx, ask))["skipped"] is True
    await sql(sqlite_db, "UPDATE event_money SET excerpt='Чек аптеки' WHERE event_id=77")
    with pytest.raises(resume.Deferred):
        await engine_role.review.review_tx(tx, ctx, ask)
    await _tick(3)
    assert (await engine_role.review.review_tx(tx, ctx, ask))["skipped"] is True and len(broker.posts) == 2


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


@pytest.mark.parametrize("engine", ["on", "off"])
async def test_only_the_engine_gets_the_texts(monkeypatch, engine):
    async def refs():
        return REFS
    monkeypatch.setattr(service.scope, "confirmed_refs", refs)
    monkeypatch.setenv("FINANCIER", "on")
    monkeypatch.setenv("FINANCIER_ENGINE", engine)
    old_cycle = isinstance(service._ask("chat:fast", resume.BACKLOG), resume.Broker)
    assert (await service.context(datetime.now(UTC))).texts is (engine == "on") is not old_cycle


@pytest.mark.parametrize("text", ["OTP: 123456", "Код подтверждения 4821", "CVV 123", "CVV2: 123", "ПИН-код 1234"])
def test_a_text_with_a_code_is_hidden_whole(text):
    shown = minimal.tx_fields({"id": 1, "amount": 5, "description": f"Перевод {text}"}, texts=True)["description"]
    assert shown == minimal.MASK


@pytest.mark.parametrize(("text", "secret"), [
    ("карта 4111111111111111", "4111111111111111"), ("пароль: hunter2secret", "hunter2secret"),
    ("IBAN UA213223130000026007233566001", "UA2132"), ("".join(('ключ ', 'sk-ant-a', 'bcdefghi', 'jklmnop1', '234')), "abcdefghijk")])
def test_bank_secrets_are_hidden(text, secret):
    assert secret not in str(minimal.obligation_fields({"id": 1, "terms": text}, texts=True))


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
