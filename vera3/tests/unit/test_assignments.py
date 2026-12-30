"""Background assignments: one live run per key, recovery after a restart. No real model calls."""
import asyncio
import gc
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import assignments, employee_tasks
from dashboard.console.studio_team import state
from sqlalchemy.exc import OperationalError
from test_pult_mcp import _open_client, _tool, dashboard, signed

__all__ = ["dashboard", "signed"]
pytestmark = pytest.mark.asyncio
URL = "/console/api/agents/assign"
LIST = "/console/api/agents/assignments"
KEY = "0c5a4c5e-6d5e-4e0f-9a53-6f3f0c1f2a11"
JOB = {"role": "translator", "task": "На русский: Hello"}


@pytest.fixture
def model(monkeypatch):
    """A model that answers only after `gate` opens."""
    gate = asyncio.Event()

    async def answer(**_kwargs):
        await gate.wait()
        return "Привет", {}

    call = AsyncMock(side_effect=answer)
    monkeypatch.setattr(employee_tasks, "chat_async_via_broker", call)
    call.gate = gate
    return call


async def _settle():
    while assignments._tasks:
        await asyncio.gather(*assignments._tasks)
        # Already-finished tasks can make gather return before the discard callbacks run.
        await asyncio.sleep(0)


async def test_number_comes_before_the_result(sqlite_db, model):
    async with client(console_app()) as owner:
        row = (await owner.post(URL, json={**JOB, "request_id": KEY})).json()
        assert (row["id"], row["state"], row["result"]) == (KEY, "running", None)
        assert (await owner.get(f"{LIST}/{KEY}")).json()["state"] == "running"
        model.gate.set()
        await _settle()
        row = (await owner.get(f"{LIST}/{KEY}")).json()
        assert (row["state"], row["result"], row["tool"]) == ("done", "Привет", "translate")
        assert [r["id"] for r in (await owner.get(LIST)).json()["items"]] == [KEY]
        assert (await owner.get(f"{LIST}/unknown-number")).status_code == 404
    async with client(console_app(), signed_in=False) as guest:
        assert (await guest.get(LIST)).status_code == 401
        assert (await guest.get(f"{LIST}/{KEY}")).status_code == 401


async def test_same_key_runs_the_model_once(sqlite_db, model):
    body = {**JOB, "request_id": KEY}
    async with client(console_app()) as owner:
        pair = await asyncio.gather(owner.post(URL, json=body), owner.post(URL, json=body))
        assert [r.json()["id"] for r in pair] == [KEY, KEY]
        model.gate.set()
        await _settle()
        assert (await owner.post(URL, json=body)).json()["result"] == "Привет"
        assert (await owner.post(URL, json={**body, "task": "Другое"})).status_code == 409
        assert (await owner.post(URL, json={**body, "request_id": "a/b"})).status_code == 422
    assert model.await_count == 1


async def test_call_without_key_still_waits(sqlite_db, model):
    model.gate.set()
    async with client(console_app()) as owner:
        reply = (await owner.post(URL, json=JOB)).json()
        assert reply["result"] == "Привет" and reply["role"] == "translator"
        assert (await owner.get(f"{LIST}/{reply['id']}")).json()["state"] == "done"


async def test_run_survives_a_dropped_caller(sqlite_db, model):
    waiting = asyncio.create_task(assignments.assign(assignments.NewAssignment(**JOB)))
    while not model.await_count:
        await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    model.gate.set()
    await _settle()
    assert (await assignments.recent_assignments()).items[0].result == "Привет"


async def test_restart_resumes_stored_assignment(sqlite_db, model):
    async with client(console_app()) as owner:
        await owner.post(URL, json={**JOB, "request_id": KEY})
        for task in list(assignments._tasks):  # what is left after the service stops: the stored row only
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assignments._live.clear()
        row = (await owner.get(f"{LIST}/{KEY}")).json()
        assert row["state"] == "running" and row["error"] is None
        await asyncio.gather(assignments.recover(), assignments.recover())
        model.gate.set()
        await _settle()
        assert (await owner.post(URL, json={**JOB, "request_id": KEY})).json()["state"] == "done"
    assert model.await_count <= 2


async def test_deadline_and_failures_are_explained(sqlite_db, model, monkeypatch):
    async with client(console_app()) as owner:
        with monkeypatch.context() as short:  # only this call waits for the deadline
            short.setattr(employee_tasks, "WAIT_S", 0.05)
            late = await owner.post(URL, json=JOB)
        assert late.status_code == 503 and "не ответил за" in late.json()["detail"]
        model.side_effect = ValueError("private text")
        broken = await owner.post(URL, json=JOB)
        assert broken.status_code == 503 and "private" not in broken.text
        model.side_effect = RuntimeError("private text")
        await owner.post(URL, json={**JOB, "request_id": KEY})
        await _settle()
        rows = (await owner.get(LIST)).json()["items"]
        assert [r["state"] for r in rows] == ["failed"] * 3
        assert "Внутренняя ошибка" in rows[0]["error"] and "private" not in str(rows)


def _full(message="disk is full"):
    return OperationalError("INSERT ...", {"body": "Привет Hello"}, Exception(message))


async def test_paid_answer_survives_a_failed_write(sqlite_db, model, monkeypatch, caplog):
    monkeypatch.setattr(assignments, "SAVE_PAUSES_S", (0, 0), raising=False)
    put, broken = state.put, True

    async def flaky(kind, key, body):
        if broken and kind == assignments.KIND and body["state"] != "running":
            raise _full()
        return await put(kind, key, body)

    monkeypatch.setattr(state, "put", flaky)
    model.gate.set()
    async with client(console_app()) as owner:
        await owner.post(URL, json={**JOB, "request_id": KEY})
        while len(asyncio.all_tasks()) > 1:
            await asyncio.wait(asyncio.all_tasks() - {asyncio.current_task()})
        gc.collect()  # an unhandled task error is logged here
        row = (await owner.get(f"{LIST}/{KEY}")).json()
        assert (row["state"], row["result"]) == ("done", "Привет")
        assert (await owner.post(URL, json={**JOB, "request_id": KEY})).json()["result"] == "Привет"
        assert (await owner.post(URL, json=JOB)).json()["result"] == "Привет"
        await _settle()
    assert "OperationalError" in caplog.text and "Hello" not in caplog.text and "Привет" not in caplog.text
    # The same write goes through once the database is back.
    broken = False
    await assignments._save(assignments._live[KEY])
    assert KEY not in assignments._live and (await state.find(assignments.KIND, KEY))["result"] == "Привет"


async def test_unstored_start_runs_nothing_and_logs_no_text(sqlite_db, model, monkeypatch, caplog):
    monkeypatch.setattr(state, "put", AsyncMock(side_effect=_full()))
    async with client(console_app()) as owner:
        reply = await owner.post(URL, json={**JOB, "request_id": KEY})
        assert reply.status_code == 503 and "не начата" in reply.json()["detail"]
    assert "Hello" not in caplog.text
    model.assert_not_awaited()


@pytest.mark.parametrize("path", ["", f"/{KEY}", "retry"])
async def test_reading_while_the_work_ends_is_not_a_failure(sqlite_db, model, monkeypatch, path):
    async with client(console_app()) as owner:
        await owner.post(URL, json={**JOB, "request_id": KEY})
        ended = False

        def late(read):
            async def wrapped(*args, **kwargs):
                nonlocal ended
                found = await read(*args, **kwargs)
                if not ended and args[0] == assignments.KIND and state._tx.get() is None:
                    ended = True  # the row was read as running, the work ends before the answer
                    model.gate.set()
                    while len(asyncio.all_tasks()) > baseline:
                        await asyncio.sleep(0.01)
                return found
            return wrapped

        baseline = len(asyncio.all_tasks()) - 1
        monkeypatch.setattr(state, "find", late(state.find))
        monkeypatch.setattr(state, "rows", late(state.rows))
        if path == "retry":
            start = assignments._start

            async def slow(job):
                nonlocal ended
                found = await start(job)
                ended = True
                model.gate.set()
                while len(asyncio.all_tasks()) > baseline:
                    await asyncio.sleep(0.01)
                return found

            monkeypatch.setattr(assignments, "_start", slow)
            row = (await owner.post(URL, json={**JOB, "request_id": KEY})).json()
        else:
            row = (await owner.get(LIST + path)).json()
            row = row["items"][0] if not path else row
        assert ended and row["state"] == "done" and row["result"] == "Привет"


async def test_running_stay_listed_and_old_ones_go(sqlite_db, model):
    async with client(console_app()) as owner:
        await state.put(assignments.KIND, "ancient-row", {"at": "2020-01-01T00:00:00.000+00:00", "state": "done",
                                                          "job": {**JOB, "read_only": False}, "role": "translator"})
        await owner.post(URL, json={**JOB, "request_id": KEY})
        for n in range(6):
            await owner.post(URL, json={**JOB, "request_id": f"other-key-{n}"})
        listed = [r["id"] for r in (await owner.get(LIST)).json()["items"]]
        assert len(listed) == 7 and listed[-1] == KEY
        model.gate.set()
        await _settle()
        assert len((await owner.get(LIST)).json()["items"]) == assignments.RECENT
        assert (await owner.get(f"{LIST}/ancient-row")).status_code == 404


async def test_secrets_are_refused_before_anything_is_stored(sqlite_db, model):
    async with client(console_app()) as owner:
        body = {"role": "translator", "task": "password: hunter2222", "request_id": KEY}
        assert (await owner.post(URL, json=body)).status_code == 422
        assert (await owner.get(LIST)).json()["items"] == []
    model.assert_not_awaited()


async def test_agent_gets_the_number_and_reads_the_result(dashboard, sqlite_db, model):
    async with _open_client() as c:
        async def call(op, **kwargs):
            return (await _tool(c, op, **kwargs))["structuredContent"]

        schema = await call("POST agents/assign", name="pult_catalog")
        assert "GET agents/assignments/{assignment_id}" in schema["body"]["properties"]["request_id"]["description"]
        started = await call("POST agents/assign", body={**JOB, "request_id": KEY})
        assert started["data"]["state"] == "running"
        model.gate.set()
        await _settle()
        row = (await call("GET agents/assignments/{assignment_id}", path={"assignment_id": KEY}))["data"]
        assert (row["result"], row["by"]) == ("Привет", "claude")
        assert (await call("POST agents/assign", body=JOB))["data"]["result"] == "Привет"


async def test_recovery_without_a_reader_preserves_author(sqlite_db, monkeypatch):
    seen = []

    async def work(job):
        seen.append(assignments.ACTOR.get())
        return {"role": job.role, "tool": "translate", "reason": "Перевод", "result": "Привет"}

    monkeypatch.setattr(assignments, "assign_employee", work)
    await state.put(assignments.KIND, KEY, {
        "at": "2026-12-30T00:00:00+00:00", "state": "running", "job": {**JOB, "read_only": False},
        "role": "translator", "by": "original-agent"})
    await asyncio.gather(assignments.recover(), assignments.recover())
    await _settle()
    row = await state.require(assignments.KIND, KEY)
    assert row["state"] == "done" and row["result"] == "Привет" and seen == ["original-agent"]
    await assignments.recover()
    assert seen == ["original-agent"]
