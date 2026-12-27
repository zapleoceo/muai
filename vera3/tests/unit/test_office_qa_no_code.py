"""An independent reviewer may close QA for work done without code, never for a submitted PR."""
import pytest
from sqlalchemy import select
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import (
    qa,
    qa_independence,
    qa_no_code,
    qa_queue,
    qa_submit,
    tasks,
)
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_events import record_event

KEY = {"task_id": "qa-no-code", "room": "main"}
HELD = {**KEY, "agent": "dot", "fencing_token": 1}
SHA = "a" * 40
REASON = "Выводы UX-аудита зафиксированы в карточке, изменений кода не требовалось"


async def setup_dev(sqlite_db):
    await tasks.open_task(**KEY, title="UX-аудит", project="Vera", agent="dot", paths=None)
    await tasks.claim(**KEY, agent="dot", lease_seconds=900)
    async with sqlite_db() as db:
        await record_event(db, **KEY, kind="qa_required", data={"role": "developer"})


async def confirm(reviewer="claude-duet"):
    return await qa_no_code.confirm_no_code(**KEY, reviewer=reviewer, reason=REASON)


async def qa_events(sqlite_db):
    async with sqlite_db() as db:
        return list(await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == KEY["task_id"], RoomTaskEventRow.kind.in_(qa.KINDS))
            .order_by(RoomTaskEventRow.id)))


@pytest.mark.asyncio
async def test_no_code_confirmation_closes_task(sqlite_db, monkeypatch):
    from vera_mcp import qa_tools

    await setup_dev(sqlite_db)
    with pytest.raises(tasks.TaskBusy, match="room_task_qa_no_code"):
        await tasks.release(**HELD, status="done")
    monkeypatch.setattr(qa_tools, "client_of", lambda ctx: ctx)
    result = await qa_tools.room_task_qa_no_code(KEY["task_id"], REASON, "claude-duet")
    assert result["status"] == qa_no_code.NO_CODE
    assert (await confirm())["revision"] == result["revision"]
    event = (await qa_events(sqlite_db))[-1]
    assert event.id == result["revision"] and event.kind == "qa_required"
    assert event.fencing_token == 1 and event.agent == "claude-duet"
    assert event.data["no_code"] is True and event.data["reason"] == REASON
    assert {k: event.data[k] for k in ("reviewer", "developer", "project")} == {
        "reviewer": "claude-duet", "developer": "dot", "project": "Vera"}
    # Not a code review: no queue item, no review stage, card says no_code.
    assert not await qa_queue.pending("main")
    assert not await qa_queue.pending("main", reviewer="claude-duet")
    card = (await qa_queue.instructions("main", [KEY]))[KEY["task_id"]]
    assert card["state"] == "qa_required" and card["no_code"] is True and card["sha"] is None
    async with sqlite_db() as db:
        assert not await under_review(db, await db.get(RoomTaskRow, ("main", KEY["task_id"])))
    assert (await tasks.release(**HELD, status="done"))["status"] == "done"


@pytest.mark.asyncio
async def test_holder_cannot_confirm_own_work(sqlite_db):
    await setup_dev(sqlite_db)
    with pytest.raises(tasks.TaskBusy, match="Свою работу"):
        await confirm("dot")
    assert len(await qa_events(sqlite_db)) == 1
    with pytest.raises(tasks.TaskBusy):
        await tasks.release(**HELD, status="done")


@pytest.mark.asyncio
async def test_service_and_empty_reason_cannot_confirm(sqlite_db):
    await setup_dev(sqlite_db)
    with pytest.raises(tasks.TaskBusy, match="агент, который проверил"):
        await confirm("office-qa")
    with pytest.raises(ValueError):
        await qa_no_code.confirm_no_code(**KEY, reviewer="claude-duet", reason="  ")
    assert len(await qa_events(sqlite_db)) == 1


@pytest.mark.asyncio
async def test_refused_after_pr_submission(sqlite_db):
    await setup_dev(sqlite_db)
    await qa_submit.submit(**HELD, repo="muai", pr=12, sha=SHA)
    with pytest.raises(tasks.TaskBusy, match="сдан PR"):
        await confirm()
    # Even if PM marks the card again, an earlier PR still needs an ordinary code review.
    async with sqlite_db() as db:
        await record_event(db, **KEY, kind="qa_required", data={"role": "developer"})
    with pytest.raises(tasks.TaskBusy, match="сдан PR"):
        await confirm()
    with pytest.raises(tasks.TaskBusy):
        await tasks.release(**HELD, status="done")


@pytest.mark.asyncio
async def test_holder_change_after_confirmation_needs_new_review(sqlite_db):
    await setup_dev(sqlite_db)
    confirmed = (await confirm())["revision"]
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY["task_id"]))
        row.fencing_token = 2
    assert (await confirm())["revision"] == confirmed  # the same developer, only the lease number is new
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY["task_id"]))
        row.lease_holder = "codex"
    with pytest.raises(tasks.TaskBusy, match="room_task_qa_no_code"):
        await tasks.release(**KEY, agent="codex", fencing_token=2, status="done")


@pytest.mark.asyncio
async def test_pause_blocks_confirmation(sqlite_db):
    from vera_shared.room.owner_task_actions import snooze_by_owner

    await setup_dev(sqlite_db)
    await snooze_by_owner(**KEY, reason="wait", span=qa_independence.LEASE)
    with pytest.raises(tasks.TaskBusy, match="приостановлен"):
        await confirm()
    assert len(await qa_events(sqlite_db)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["url", "pr"])
async def test_incident_reference_with_independent_confirmation(sqlite_db, kind):
    await setup_dev(sqlite_db)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY["task_id"]))
        row.refs = [{"kind": kind, "ref": "https://github.com/zapleoceo/muai/pull/12"}]
    await confirm()
    if kind == "url":
        assert (await tasks.release(**HELD, status="done"))["status"] == "done"
    else:
        with pytest.raises(tasks.TaskBusy, match="room_task_qa_submit"):
            await tasks.release(**HELD, status="done")


@pytest.mark.asyncio
async def test_pr_after_confirmation_requires_code_review(sqlite_db):
    await setup_dev(sqlite_db)
    await confirm()
    submitted = await qa_submit.submit(**HELD, repo="muai", pr=12, sha=SHA)
    assert submitted["status"] == "qa_submitted"
    assert [i["revision"] for i in await qa_queue.pending("main")] == [submitted["revision"]]
    with pytest.raises(tasks.TaskBusy, match="room_task_qa_submit"):
        await tasks.release(**HELD, status="done")
    with pytest.raises(tasks.TaskBusy, match="сдан PR"):
        await confirm()
