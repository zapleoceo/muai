"""A later source, lease or invalid branch cannot inherit a package receipt."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from sqlalchemy import event, select
from test_office_auto_release import SHA, _card, _handed, _record, hub
from test_office_qa import HELD, KEY, setup_dev
from test_qa_batch import A, B, api, latest, submit
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import qa_inventory, qa_submit, qa_take, qa_verdict
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

__all__ = ["api", "hub"]
pytestmark = pytest.mark.asyncio


async def pin(db, pr: int, sha: str) -> None:
    await _record(db, "waiting", KEY["task_id"], agent="dot", fencing_token=1,
                  data={"ci": {"repo": "muai", "pr": pr, "head_sha": sha, "check": "test"}})


async def test_conflicting_later_pin_requires_explicit_source(sqlite_db, api):
    await setup_dev(sqlite_db)
    await qa_submit.submit(**HELD, repo="muai", pr=1, sha=A)
    await pin(sqlite_db, 2, B)
    with pytest.raises(TaskBusy, match="source_pr"):
        await qa_submit.submit(**HELD, repo="muai", pr=7, sha=SHA, batch=True)
    with pytest.raises(TaskBusy):
        await submit(1, A)
    revision = (await submit(2, B))["revision"]
    assert (await latest(sqlite_db)).data["package"]["source"]["sha"] == B
    assert (await qa_submit.submit(**HELD, repo="muai", pr=7, sha=SHA, batch=True))["revision"] == revision


async def test_pin_during_review_defers_both_verdicts(sqlite_db, api):
    await setup_dev(sqlite_db)
    revision = (await submit(1, A))["revision"]
    rev, _, _ = await qa_take.start(**KEY, revision=revision, ci=1, base=A, tree=B)
    await pin(sqlite_db, 2, B)
    for approved in (False, True):
        with pytest.raises(TaskBusy):
            await qa_verdict.finish(**KEY, revision=rev, approved=approved, reason="old source")
        assert (await latest(sqlite_db)).id == rev


async def test_release_cannot_use_a_when_b_was_pinned_later(sqlite_db, hub, api):
    await _handed(sqlite_db)
    await _record(sqlite_db, "qa_submitted", fencing_token=1,
                  data={"project": "muai", "repo": "muai", "pr": 1, "sha": A})
    await _record(sqlite_db, "waiting", fencing_token=1,
                  data={"ci": {"repo": "muai", "pr": 2, "head_sha": B, "check": "test"}})
    hub.pr["head"]["ref"] = "claude/release-x"
    hub.run("success")
    await hub.tick()
    await hub.tick()
    assert not hub.calls and (await _card(sqlite_db)).lease_holder == "claude"


async def test_new_fence_requires_new_package_revision(sqlite_db, api):
    await setup_dev(sqlite_db)
    before = (await submit())["revision"]
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", KEY["task_id"]))
        row.fencing_token += 1
    args = {**HELD, "fencing_token": 2, "repo": "muai", "pr": 7, "sha": SHA, "batch": True}
    after = await qa_submit.submit(**args)
    assert after["revision"] > before
    assert (await latest(sqlite_db)).data["package_fence"] == 2
    assert (await qa_submit.submit(**args))["revision"] == after["revision"]


@pytest.mark.parametrize("ref", ["", None, False, " ", "oops//branch", "feature..bad", "bad.lock", "a\\b"])
async def test_auto_release_rejects_invalid_branch(sqlite_db, hub, ref):
    await _handed(sqlite_db)
    hub.pr["head"]["ref"] = ref
    hub.run("success")
    await hub.tick()
    await hub.tick()
    assert not hub.calls and (await _card(sqlite_db)).lease_holder == "claude"


@pytest.mark.parametrize("race", ["pause", "pin", "progress", "qa_required"])
async def test_read_outside_lock_rechecks_state_before_writing(sqlite_db, api, monkeypatch, race):
    await setup_dev(sqlite_db)
    before = await latest(sqlite_db)
    read, session = qa_inventory.read, qa_submit.get_session
    inside = False

    @asynccontextmanager
    async def monitored():
        nonlocal inside
        async with session() as s:
            inside = True
            try:
                yield s
            finally:
                inside = False

    async def change(*args):
        assert not inside
        proof = await read(*args)
        if race == "pause":
            await pause_by_owner(**KEY, reason="stop")
        elif race == "pin":
            await pin(sqlite_db, 2, B)
        else:
            await _record(sqlite_db, race, KEY["task_id"], agent="dot", fencing_token=1)
        return proof

    monkeypatch.setattr(qa_submit, "get_session", monitored)
    monkeypatch.setattr(qa_inventory, "read", change)
    with pytest.raises(TaskBusy):
        await submit(1, A)
    after = await latest(sqlite_db)
    assert after.kind == "qa_required"
    assert (after.id > before.id) == (race == "qa_required")


@pytest.mark.parametrize("raced", [None, "progress", "rebind"])
async def test_rolled_back_renewal_consumes_a_sequence_value(sqlite_db, api, monkeypatch, raced):
    """PostgreSQL does not recycle sequence numbers after rolling back a tentative rebind."""
    await setup_dev(sqlite_db)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY["task_id"]))
        row.lease_until = utc_naive_now() - timedelta(minutes=5)
    await _record(sqlite_db, "lease_expired", KEY["task_id"], agent="watchdog", fencing_token=1,
                  data={"holder": "dot", "holder_instance": None, "holder_epoch": None})
    ids = []

    def sequence(_mapper, _connection, target):
        if target.kind == "rebind" and target.task_id == KEY["task_id"]:
            target.id = 10000 + len(ids)
            ids.append(target.id)

    read = qa_inventory.read

    async def intervening(*args):
        if raced:
            await _record(sqlite_db, raced, KEY["task_id"], agent="dot", fencing_token=1)
        return await read(*args)

    monkeypatch.setattr(qa_inventory, "read", intervening)
    event.listen(RoomTaskEventRow, "before_insert", sequence)
    try:
        if raced:
            with pytest.raises(TaskBusy, match="изменилось"):
                await submit()
        else:
            assert (await submit())["status"] == "qa_submitted"
    finally:
        event.remove(RoomTaskEventRow, "before_insert", sequence)
    assert ids == [10000, 10001]
    async with sqlite_db() as db:
        committed = await db.scalars(select(RoomTaskEventRow.id).where(
            RoomTaskEventRow.task_id == KEY["task_id"], RoomTaskEventRow.kind == "rebind"))
        assert list(committed) == ([] if raced == "progress" else [10001])
