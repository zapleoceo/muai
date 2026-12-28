"""Synthetic dispatcher failures at the receipt boundary and overlapping retries."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import dispatch, recovery
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import select
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("committed", [False, True], ids=["before_commit", "after_commit"])
async def test_linked_reply_survives_interrupted_commit(sqlite_db, monkeypatch, committed):
    await configure()
    await add(sqlite_db, event(1), event(2))
    task = (await dispatch.enqueue(1))["task_id"]
    agent = AsyncMock(return_value={"route": "linked", "linked": task})

    async def notices():
        async with sqlite_db() as db:
            return list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "info")))

    # finish_input runs inside the transaction after receipt confirmation.
    # after_decision runs immediately after the transaction exits.
    with monkeypatch.context() as patch:
        target = (rapid.mark_read, "after_decision") if committed else (jobs, "finish_input")
        original = getattr(*target)

        def interrupt(*args, **kwargs):
            if not committed:
                original(*args, **kwargs)
            raise RuntimeError("interrupted dispatcher")

        patch.setattr(*target, interrupt)
        with pytest.raises(RuntimeError, match="interrupted dispatcher"):
            await rapid.process_event(await lease(2), agent=agent)

    receipt = await st.find(repo.RECEIPT, "2")
    assert bool(receipt) == committed
    assert len(await notices()) == int(committed)
    assert (await st.require(jobs.INPUT, "2"))["state"] == ("decided" if committed else "queued")
    await rapid.process_event(await lease(2), agent=agent)
    saved = await st.require(repo.RECEIPT, "2")
    assert saved["task_id"] == task and saved["decision"] == "action"
    if committed:
        assert receipt == saved
        agent.assert_awaited_once()
    [notice] = await notices()
    assert notice.task_id == task and "#event:2" in notice.body


async def test_manual_retry_during_automatic_decision(sqlite_db):
    await configure()
    await add(sqlite_db, event(1))
    due = jobs.stamp(utc_naive_now() + timedelta(minutes=1))
    ticket = await lease(1, manual_review=True, due=due)
    started, resume = asyncio.Event(), asyncio.Event()

    async def decide(*_):
        started.set()
        await resume.wait()
        return {"route": "memory"}

    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        group.create_task(rapid.process_event(ticket, agent=decide))
        await started.wait()
        with pytest.raises(HTTPException) as exc:
            await recovery.retry_one(1)
        assert exc.value.status_code == 409
        assert (await st.require(jobs.INPUT, "1"))["fence"] == ticket["fence"]
        resume.set()
    assert (await st.require(repo.RECEIPT, "1"))["decision"] == "memory"
    assert (await st.require(jobs.INPUT, "1"))["state"] == "decided"
