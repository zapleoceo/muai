"""The visit never takes another session's work or silently acknowledges an answer."""
import pytest
from vera_shared.db import models_office_dispatch, models_office_routing  # noqa: F401
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.visit import visit_work

pytestmark = pytest.mark.asyncio


async def visit(handle, project=None):
    return await visit_work(room="main", agent="claude", instance=handle, project=project,
                            session=None, account=None, lease_seconds=600)


async def test_dispatcher_assignment_repeat_and_same_principal(sqlite_db):
    first = (await register_instance(principal="claude"))["instance"]
    other = (await register_instance(principal="claude"))["instance"]
    assert (await visit(first))["action"] == "wait"
    async with sqlite_db() as db:
        for key in ("one", "two"):
            db.add(RoomTaskRow(room="main", task_id=key, created_by="dot", project="Office",
                               responsible="Server_Dispatcher", auto_pickup=True))
        await db.commit()
    result = await visit(first)
    assert result["action"] == "claimed"
    replay = await visit(first)
    assert replay["action"] == "continue"
    for key in ("task_id", "lease_until", "fencing_token"):
        assert replay["task"][key] == result["task"][key]
    another = await visit(other)
    assert another["action"] == "claimed"
    assert another["task"]["task_id"] != replay["task"]["task_id"]


async def test_dependencies_and_manual_only(sqlite_db):
    handle = (await register_instance(principal="claude"))["instance"]
    async with sqlite_db() as db:
        for key, auto in (("private", False), ("dependent", True)):
            db.add(RoomTaskRow(room="main", task_id=key, created_by="dot", project="Office",
                               auto_pickup=auto, depends_on=["private"] if auto else []))
        await db.commit()
    result = await visit(handle)
    assert result["action"] == "wait" and result["task"] is None
    assert "зависимости" in result["reason"] and "private" not in str(result)


async def test_offer_before_general_queue(sqlite_db, monkeypatch):
    from office_e4_synthetic import offered, open_task, ready_executor, set_policy

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    handle = await ready_executor()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "secret")
    offer = await offered(sqlite_db, "secret")
    result = await visit(handle)
    assert result["action"] == "accept_offer" and result["offer_id"] == offer.offer_id
    assert result["task"] is None and "secret" not in str(result)
    async with sqlite_db() as db:
        assert not (await db.get(RoomTaskRow, ("main", "secret"))).lease_holder


async def test_answer_then_resume_requires_rebind(sqlite_db):
    from vera_shared.room import questions

    handle = (await register_instance(principal="claude"))["instance"]
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room="main", task_id="reply", created_by="dot", auto_pickup=True))
        await db.commit()
    task = (await visit(handle))["task"]
    asked = await questions.ask(room="main", task_id="reply", agent="claude", instance=handle,
                                fencing_token=task["fencing_token"], question="continue?")
    await questions.answer(room="main", task_id="reply", qid=asked["qid"], text="yes")
    replay = await visit(handle)
    assert replay["state"] == "answered" and "room_task_answer_ack" in replay["reason"]
    resumed = (await register_instance(principal="claude", resume=handle))["instance"]
    result = await visit(resumed)
    assert result["action"] == "rebind" and result["task_id"] == "reply"
    assert result["task"] is None and "fencing_token" not in result


@pytest.mark.parametrize("by,words", [("pm", "ответ PM"), ("owner", "ответ владельца")])
async def test_the_executor_sees_who_answered(sqlite_db, by, words):
    from vera_shared.room import questions

    handle = (await register_instance(principal="claude"))["instance"]
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room="main", task_id="reply", created_by="dot", auto_pickup=True))
        await db.commit()
    token = (await visit(handle))["task"]["fencing_token"]
    asked = await questions.ask(room="main", task_id="reply", agent="claude", instance=handle,
                                fencing_token=token, question="continue?")
    await questions.answer(room="main", task_id="reply", qid=asked["qid"], text="yes", by=by)
    reason = (await visit(handle))["reason"]
    assert words in reason and ("не согласие владельца" in reason) == (by == "pm")
