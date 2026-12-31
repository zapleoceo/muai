"""A coordinator lifts the pause an executor left behind, under its own name and without a lease.

The owner's pause is a decision of the owner: this action never touches it. A personal card is lifted only
by those who handle personal matters."""
from __future__ import annotations

import pytest
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room import owner_actions, privacy, task_progress, tasks
from vera_shared.room.owner_block import BY_HOLDER, BY_OWNER, pause_state
from vera_shared.room.source_kind import AGENT, HUMAN
from vera_shared.room.tasks import TaskBusy, TaskNotFound

pytestmark = pytest.mark.asyncio

R, T = "main", "T-pause"


async def _paused_by_holder() -> None:
    held = await tasks.claim(room=R, task_id=T, agent="claude", lease_seconds=900, title="Работа")
    await task_progress.set_state(room=R, task_id=T, agent="claude", fencing_token=held["fencing_token"],
                                  state="paused", reason="жду")


async def _pauses() -> dict[str, bool]:
    async with get_session() as s:
        return await pause_state(s, R, T)


async def _lift(actor: str, **more) -> dict:
    return await owner_actions.resume_holder_pause(room=R, task_id=T, reason="исполнитель ушёл", actor=actor, **more)


async def test_the_executors_pause_is_lifted_under_the_callers_name_and_the_owners_stays(sqlite_db):
    await _paused_by_holder()
    await owner_actions.pause_by_owner(room=R, task_id=T, reason="стоп")
    assert await _pauses() == {BY_HOLDER: True, BY_OWNER: True}
    lifted = await _lift("dot", via="pult_mcp")
    assert lifted["changed"] and (lifted["lease_holder"], lifted["fencing_token"]) == ("claude", 1)
    assert await _pauses() == {BY_HOLDER: False, BY_OWNER: True}
    assert not (await _lift("dot"))["changed"]  # nothing to lift: no second record
    async with get_session() as s:
        events = list(await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == T, RoomTaskEventRow.kind == "resumed")))
    assert [(e.agent, e.source_kind, e.data["by"], e.data["via"], e.data["holder"]) for e in events] == [
        ("dot", AGENT, BY_HOLDER, "pult_mcp", "claude")]


async def test_the_owner_lifts_it_as_the_owner(sqlite_db):
    await _paused_by_holder()
    assert (await _lift(owner_actions.OWNER_AGENT))["changed"]
    async with get_session() as s:
        event = await s.scalar(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == T, RoomTaskEventRow.kind == "resumed"))
    assert (event.agent, event.source_kind, event.data["by"]) == ("owner", HUMAN, BY_HOLDER)


async def test_a_personal_card_is_lifted_only_by_those_who_handle_personal_matters(sqlite_db):
    await _paused_by_holder()
    await privacy.mark_card(room=R, task_id=T, personal=True, agent="owner", source_kind=HUMAN)
    with pytest.raises(TaskBusy, match="personal"):
        await _lift("claude", curator=False)
    assert (await _pauses())[BY_HOLDER]
    assert (await _lift("claude-duet", curator=True))["changed"]


async def test_a_missing_card_and_an_empty_reason_are_refused(sqlite_db):
    with pytest.raises(TaskNotFound):
        await _lift("dot")
    await _paused_by_holder()
    with pytest.raises(ValueError):
        await owner_actions.resume_holder_pause(room=R, task_id=T, reason=" ", actor="dot")
    assert (await _pauses())[BY_HOLDER]
