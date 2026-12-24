"""An app session reports its own work: the bounds are the server's, a repeat changes nothing."""
from __future__ import annotations

from datetime import timedelta
from typing import get_args

import pytest
from dashboard.console.card_tokens import SESSION, STAGES
from sqlalchemy import select
from test_short_tools import CARD, office  # noqa: F401
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow
from vera_shared.room import session_runs, task_progress, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.task_errors import NoOpenRun, StaleLease
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
USED = {"model": "claude-opus-5-6", "input_tokens": 1000, "cache_read_tokens": 900, "output_tokens": 50,
        "calls": 7, "source": "client_journal"}
LEASE = {"room": "main", "agent": "dot", "lease_seconds": 600}


async def receipts() -> list[UsageLogRow]:
    async with get_session() as db:
        return list(await db.scalars(select(UsageLogRow).order_by(UsageLogRow.id)))


async def marks(task_id: str) -> list[dict]:
    log = await task_progress.history(room="main", task_id=task_id, since_id=None, limit=50)
    return [e["data"]["session_run"] for e in log if "session_run" in (e["data"] or {})]


async def take(task_id: str, handle: str | None = None, **extra) -> dict:
    held = await tasks.claim(**LEASE, task_id=task_id, instance=handle, **extra)
    return {"room": "main", "agent": "dot", "task_id": task_id, "instance": handle,
            "fencing_token": held["fencing_token"]}


async def test_a_run_over_the_short_tool(office):  # noqa: F811
    async with office() as o:
        me = {"instance": await o.enter("claude", session="Laptop")}
        await o.call("claude", "task_open", **me, **CARD)
        taken = await o.call("claude", "task_claim", **me, task_id="short-1")
        held = {**me, "task_id": "short-1", "fencing_token": taken["task"]["fencing_token"]}
        assert "no_open_run" in await o.refused("claude", "task_update", **held, run="stop")
        for wrong in ({"run": "start", "usage": [USED]}, {"run": "stop", "stage": "qa"}, {"stage": "work"},
                      {"run": "start", "stage": "release"}, {"run": "pause"}):
            await o.refused("claude", "task_update", **held, **wrong)
        began = await o.call("claude", "task_update", **held, run="start")
        assert set(began["run"]) == {"id", "started_at"} and began["run"]["started_at"].endswith("Z")
        assert (await o.call("claude", "task_update", **held, run="start"))["run"] == {**began["run"], "repeated": True}
        for wrong in ({"cache_read_tokens": 1001}, {"input_tokens": -1}, {"output_tokens": 2**31}, {"calls": 0},
                      {"source": "estimate"}, {"model": "raw text"}, {"input_tokens": 1.5}, {"note": "text"}):
            await o.refused("claude", "task_update", **held, run="stop", usage=[{**USED, **wrong}])
        for wrong in ([], [USED, USED]):
            await o.refused("claude", "task_update", **held, run="stop", usage=wrong)
        assert await receipts() == [] and len(await marks("short-1")) == 1
        other = {**USED, "model": "claude-haiku-5-5"}
        ended = await o.call("claude", "task_update", **held, run="stop", usage=[USED, other], progress="Done")
        assert ended["run"]["id"] == began["run"]["id"] and ended["run"]["stopped_at"]
        again = await o.call("claude", "task_update", **held, run="stop", usage=[{**USED, "input_tokens": 5000}])
        assert again["run"] == {**ended["run"], "repeated": True}
    rows = await receipts()
    key = f"session:{began['run']['id']}"
    assert [(r.receipt_key, r.workflow, r.tokens_in, r.tokens_out) for r in rows] == [
        (f"{key}:0", SESSION, 1000, 50), (f"{key}:1", SESSION, 1000, 50)]
    assert rows[0].cost_usd == 0 and rows[0].meter["billing_type"] == "subscription"
    assert {name: rows[0].meter[name] for name in ("room", "task", "agent", "served", "cache", "stage", "calls", "source")} == {
        "room": "main", "task": "short-1", "agent": "claude", "served": "claude-opus-5-6", "cache": 900,
        "stage": "work", "calls": 7, "source": "client_journal"}


async def test_runs_of_one_session_on_two_cards_overlap(sqlite_db):
    first, second = await take("a"), await take("b")
    await session_runs.report_run(**first, state="start")
    await session_runs.report_run(**second, state="start", stage="qa")
    assert "repeated" not in (await session_runs.report_run(**first, state="stop"))["run"]
    assert "repeated" not in (await session_runs.report_run(**second, state="stop"))["run"]
    assert [m["state"] for m in await marks("a")] == [m["state"] for m in await marks("b")] == ["start", "stop"]
    assert await receipts() == []
    await session_runs.report_run(**first, state="start")
    assert [m["state"] for m in await marks("a")] == ["start", "stop", "start"]


async def test_a_lost_receipt_is_written_by_the_repeat(sqlite_db, monkeypatch):
    held = await take("a")
    await session_runs.report_run(**held, state="start")

    async def lost(*_args, **_kwargs) -> None:
        """The receipt never reached the table."""

    with monkeypatch.context() as broken:
        broken.setattr(session_runs, "save_receipt", lost)
        await session_runs.report_run(**held, state="stop", usage=[USED])
    assert await receipts() == []
    for _ in range(2):
        await session_runs.report_run(**held, state="stop")
    assert [r.tokens_in for r in await receipts()] == [1000]


@pytest.mark.parametrize("shift", [timedelta(minutes=-1), timedelta(0), timedelta(minutes=1)])
async def test_the_end_is_never_before_the_start(sqlite_db, monkeypatch, shift):
    held = await take("a")
    clock = utc_naive_now() + timedelta(minutes=5)
    monkeypatch.setattr(session_runs, "utc_naive_now", lambda: clock)
    began = (await session_runs.report_run(**held, state="start"))["run"]["started_at"]
    monkeypatch.setattr(session_runs, "utc_naive_now", lambda: clock + shift)
    ended = (await session_runs.report_run(**held, state="stop"))["run"]
    assert (began, ended["started_at"]) == (f"{clock.isoformat()}Z",) * 2
    assert ended["stopped_at"] == f"{max(clock, clock + shift).isoformat()}Z"


async def test_only_the_instance_that_began_ends_the_run(sqlite_db):
    mine, other = [await register_instance(principal="dot", label=name) for name in ("one", "two")]
    held = await take("a", mine["instance"])
    await session_runs.report_run(**held, state="start")
    with pytest.raises(StaleLease):
        await session_runs.report_run(**{**held, "instance": other["instance"]}, state="stop")
    seized = await take("a", other["instance"], takeover=True)
    with pytest.raises(StaleLease):
        await session_runs.report_run(**held, state="stop")
    with pytest.raises(NoOpenRun):
        await session_runs.report_run(**seized, state="stop")
    back = await take("a", mine["instance"], takeover=True)
    with pytest.raises(NoOpenRun):  # the card was away, the end of the first run is unknown
        await session_runs.report_run(**back, state="stop")
    assert "repeated" not in (await session_runs.report_run(**back, state="start"))["run"]


async def test_a_reconnect_keeps_the_run_and_a_return_of_the_card_does_not(sqlite_db):
    first = await register_instance(principal="dot", label="one")
    held = await take("a", first["instance"])
    began = await session_runs.report_run(**held, state="start")
    again = await register_instance(principal="dot", label="one", resume=first["instance"])
    held = await take("a", again["instance"])
    ended = await session_runs.report_run(**held, state="stop")
    assert ended["run"]["id"] == began["run"]["id"]
    await session_runs.report_run(**held, state="start")
    await tasks.release(room="main", task_id="a", agent="dot", fencing_token=held["fencing_token"], status="open",
                        instance=again["instance"])
    with pytest.raises(NoOpenRun):
        await session_runs.report_run(**await take("a", again["instance"]), state="stop")


async def test_stages_are_those_of_the_accounting():
    assert set(get_args(session_runs.RunStage)) < set(STAGES)
