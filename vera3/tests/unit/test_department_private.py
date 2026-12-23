"""A private role leaves no texts in a finished event, whatever way it ends."""
from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest
from dashboard.console import studio_broker
from dashboard.console.department import role_worker, roles, routing, store
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import text
from test_department_sending import (  # noqa: F401
    broker,
    refusal,
    tick,
)

pytestmark = pytest.mark.asyncio
SECRET = "Ivan 1234.56"  # ASCII: JSON columns escape other letters


def _role(*, private=True, apply=None):
    async def prepare(row):
        return roles.Request([{"role": "user", "content": SECRET}], memo={"turns": [SECRET]})

    async def finish(row, answer):
        return roles.Done("Готово")

    return roles.register(roles.Role("finance", "Финансист", "agent.office", prepare, apply or finish, private=private))


async def _event():
    return await roles.enqueue("finance", "finance", "transaction", "t1", {"tx_id": 1})


async def _raw(db) -> str:
    """Everything the engine tables hold, as stored."""
    async with db() as s:
        return json.dumps([[str(v) for v in row] for table in ("runs", "steps", "calls")
                           for row in await s.execute(text(f"SELECT * FROM department_{table}"))], ensure_ascii=False)


def _kept(row, call):
    assert (call["request"], call["reply"], call["job_id"]) == (None, None, 1)
    assert "memo" not in row and "correction" not in row


async def test_done_keeps_the_model_the_spend_and_the_outcome(sqlite_db, broker):  # noqa: F811
    _role()
    broker.text = SECRET
    event = await _event()
    await tick()
    assert SECRET in await _raw(sqlite_db)
    await tick()
    row, call = await store.require(event["id"]), await store.last_call(event["id"])
    _kept(row, call)
    assert (row["state"], row["answer"], row["spend"]["cost_usd"]) == ("done", "Готово", 0.5)
    assert (call["model_served"], call["tokens_in"]) == ("sonnet", 100)
    assert SECRET not in await _raw(sqlite_db)


@pytest.mark.parametrize("way", ["fail", "stop", "lost"])
async def test_failed_and_cancelled_are_erased_too(sqlite_db, broker, way):  # noqa: F811
    async def refuse(row, answer):
        return roles.Fail("Не подошло")

    _role(apply=refuse)
    broker.text = SECRET
    event = await _event()
    await tick()
    if way == "stop":
        async with st.atomic():
            await routing.record(await store.require(event["id"]), "cancelled", "control", "Остановлено")
    elif way == "lost":
        broker.jobs.clear()
    await tick()
    row = await store.require(event["id"])
    assert row["state"] == ("cancelled" if way == "stop" else "failed")
    _kept(row, await store.last_call(event["id"]))
    assert SECRET not in await _raw(sqlite_db)


async def test_an_unconfirmed_turn_keeps_what_a_person_needs(sqlite_db, broker):  # noqa: F811
    _role()
    broker.text = SECRET
    event = await _event()
    await tick()
    broker.jobs.clear()
    await tick()
    row, call = await store.require(event["id"]), await store.last_call(event["id"])
    assert (row["state"], call["state"]) == ("failed", "unconfirmed")
    _kept(row, call)
    assert "№1 " in row["error"] and call["ticket"] and row["jobs"] == [1]


async def test_a_turn_without_a_number_keeps_the_ticket_and_the_reason(sqlite_db, broker):  # noqa: F811
    _role()
    broker.fail = [refusal(409, None)]
    event = await _event()
    await tick()
    row, call = await store.require(event["id"]), await store.last_call(event["id"])
    assert (row["state"], call["state"], call["request"]) == ("failed", "unconfirmed", None)
    assert call["ticket"] and "Сверьте" in row["error"] and SECRET not in await _raw(sqlite_db)


@pytest.mark.parametrize("error", [RuntimeError(SECRET), HTTPException(409, SECRET), HTTPException(503, SECRET)])
@pytest.mark.parametrize("place", ["prepare", "apply", "effect", "intake"])
async def test_the_text_of_an_exception_is_never_recorded(sqlite_db, broker, caplog, error, place):  # noqa: F811
    caplog.set_level("INFO")

    async def broken(*_args):
        raise error

    async def effect(row, answer):
        return roles.Done("Готово", broken)

    role = _role(apply={"apply": broken, "effect": effect}.get(place))
    changed = {"prepare": {"prepare": broken}, "intake": {"intake": broken}}.get(place, {})
    roles.ROLES["finance"] = replace(role, **changed)
    event = await _event()
    await tick(2)
    row = await store.require(event["id"])
    told = json.dumps([row["trace"], row.get("error")], ensure_ascii=False)
    assert SECRET not in told and SECRET not in caplog.text and type(error).__name__ in told + caplog.text


@pytest.mark.parametrize(("code", "shown"), [
    ("quota_exhausted", "quota_exhausted"), (f"cli_error: {SECRET}", "неизвестный код"),
    ("ivan_shop", "неизвестный код"), ([SECRET], "неизвестный код")])
async def test_only_a_known_broker_code_is_recorded(sqlite_db, broker, caplog, code, shown):  # noqa: F811
    caplog.set_level("INFO")
    _role()
    broker.status = {"status": "error", "error_code": code, "error": SECRET, "text": SECRET, "provider": SECRET,
                     "model_served": SECRET, "billing_type": SECRET, "key_tier": SECRET, "tokens_in": SECRET,
                     "cost_usd": SECRET, "billed_usd": SECRET}
    event = await _event()
    for _ in range(12):
        await tick()
        if (row := await store.require(event["id"]))["state"] == "failed":
            break
        await store.save({**row, "due": None})
    assert row["state"] == "failed" and f"({shown})" in row["error"]
    assert sum(f"({shown})" in entry["message"] for entry in row["trace"]) == 3
    raw = await _raw(sqlite_db)
    assert SECRET not in raw + caplog.text and "ivan_shop" not in raw


async def test_the_answer_leaves_only_checked_numbers_and_names(sqlite_db, broker):  # noqa: F811
    _role()
    broker.status = {"status": "done", "text": SECRET, "error": SECRET, "error_code": SECRET, "provider": SECRET,
                     "model": SECRET, "model_served": SECRET, "billing_type": SECRET, "key_tier": SECRET,
                     "tokens_in": SECRET, "tokens_out": SECRET, "cost_usd": SECRET, "billed_usd": SECRET}
    event = await _event()
    await tick(2)
    assert (await store.require(event["id"]))["state"] == "done"
    assert SECRET not in await _raw(sqlite_db)


async def test_a_broker_refusal_never_quotes_the_response(sqlite_db, monkeypatch):
    codes = [400, 401, 403, 404, 409, 422, 429, 500, 503]

    class Client(httpx.AsyncClient):
        def __init__(self, **options):
            super().__init__(**options, transport=httpx.MockTransport(
                lambda _request: httpx.Response(codes.pop(), json={"detail": SECRET, "error": SECRET})))

    monkeypatch.setenv("BROKER_URL", "http://broker")
    monkeypatch.setenv("BROKER_PROJECT_KEY", "k")
    monkeypatch.setattr(studio_broker.httpx, "AsyncClient", Client)
    while codes:
        with pytest.raises(studio_broker.BrokerError) as refused:
            await studio_broker.request("jobs", post={})
        assert SECRET not in role_worker.reason({"private": True}, refused.value)


async def test_an_unfinished_event_keeps_the_exact_request(sqlite_db, broker):  # noqa: F811
    _role()
    broker.lost, broker.fail = True, [refusal(502)]
    event = await _event()
    await tick()
    row, call = await store.require(event["id"]), await store.last_call(event["id"])
    assert (row["state"], call["state"]) == ("sending", "sent") and row["memo"] and call["request"]
    broker.lost = False
    await tick(3, wait=True)
    assert (await store.require(event["id"]))["state"] == "done" and len(broker.jobs) == 1


async def test_a_failed_erase_keeps_the_event_open(sqlite_db, broker, monkeypatch):  # noqa: F811
    _role()
    event = await _event()
    await tick()

    async def broken(_key):
        raise RuntimeError("database")

    monkeypatch.setattr(store, "erase_texts", broken)
    await tick()
    row = await store.require(event["id"])
    assert row["state"] == "running" and (await store.last_call(event["id"]))["reply"]


async def test_other_roles_keep_their_texts(sqlite_db, broker):  # noqa: F811
    _role(private=False)
    event = await _event()
    await tick(2)
    row, call = await store.require(event["id"]), await store.last_call(event["id"])
    assert row["state"] == "done" and row["memo"] and call["request"] and call["reply"]


@pytest.mark.parametrize("status", ["done", "error"])
@pytest.mark.parametrize("known", [True, False, None])
async def test_only_a_model_of_the_catalogue_is_recorded(sqlite_db, broker, status, known):  # noqa: F811
    _role()
    if known is None:
        broker.models = refusal(503)
    elif not known:
        broker.models = [{"id": "other", "owned_by": "other"}]
    broker.status = {"status": status}
    event = await _event()
    await tick(2)
    assert (await store.last_call(event["id"]))["model_served"] == ("sonnet" if known else None)
    if status == "done":
        async with sqlite_db() as s:
            receipt = (await s.execute(text("SELECT provider, model, tokens_in FROM usage_log"))).one()
        assert tuple(receipt) == (("claude-sub", "sonnet", 100) if known else ("broker", "", 100))
