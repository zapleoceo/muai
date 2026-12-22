"""A private role leaves no texts in a finished event, whatever way it ends."""
from __future__ import annotations

import json

import pytest
from dashboard.console.department import roles, routing, store
from dashboard.console.studio_team import state as st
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
