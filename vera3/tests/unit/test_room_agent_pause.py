"""Пауза исполнителя без аренды: кто её снимает, а что остаётся за владельцем и держателем."""
from __future__ import annotations

from datetime import timedelta

import pytest
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import (
    agent_pause,
    owner_actions,
    questions,
    task_change,
    task_progress,
    tasks,
)
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.owner_block import BY_HOLDER, BY_OWNER, OwnerBlock, pause_state
from vera_shared.room.task_wait import wait
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
R, T = "main", "AP1"
PAUSER = "claude"
REASON = "блокер снят: доступ выдан"


async def mutate(**fields) -> None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, T))
        for name, value in fields.items():
            setattr(row, name, value)


async def card() -> RoomTaskRow:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, T))
        s.expunge(row)
        return row


async def pauses() -> dict[str, bool]:
    async with get_session() as s:
        return await pause_state(s, R, T)


async def events(kind: str) -> list[dict]:
    history = await task_progress.history(room=R, task_id=T, since_id=None, limit=200)
    return [event for event in history if event["kind"] == kind]


async def claimed() -> int:
    task = await tasks.claim(room=R, task_id=T, agent=PAUSER, lease_seconds=600)
    return task["fencing_token"]


async def claimed_and_paused() -> int:
    tok = await claimed()
    await task_progress.set_state(room=R, task_id=T, agent=PAUSER, fencing_token=tok,
                                  state="paused", reason="жду доступ")
    return tok


async def paused_and_left(**fields) -> int:
    """Исполнитель поставил паузу, потом аренды не стало: карточка в очереди без держателя."""
    tok = await claimed_and_paused()
    await mutate(**{"status": "open", "lease_holder": None, "lease_until": None,
                    "holder_instance": None, "holder_epoch": None, **fields})
    return tok


async def resume(agent: str, tok: int) -> dict:
    return await task_progress.set_state(room=R, task_id=T, agent=agent, fencing_token=tok,
                                         state="resumed", reason=REASON)


@pytest.mark.parametrize("agent", [PAUSER, "dot", "claude-duet"])
async def test_pauser_and_studio_accounts_lift_the_pause_without_a_lease(sqlite_db, agent):
    tok = await paused_and_left(auto_pickup=False)
    got = await resume(agent, tok)
    assert await pauses() == {BY_HOLDER: False, BY_OWNER: False}
    after = await card()
    # статус, ручной автоподбор и аренда прежние: карточку никто не взял и не отнял
    assert (got["status"], after.status, after.auto_pickup) == ("open", "open", False)
    assert (after.lease_holder, after.fencing_token) == (None, tok)
    event = (await events("resumed"))[-1]
    assert (event["agent"], event["text"]) == (agent, REASON)
    assert event["data"] == {"by": BY_HOLDER, "actor": agent, "lift": agent_pause.NO_LEASE,
                             "paused_by": PAUSER}


async def gate() -> str | None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, T))
        refusal = await check_new_lease(s, row, utc_naive_now(), agent="codex", via="next")
        return refusal.code if refusal else None


async def test_the_queue_gives_the_card_again_after_the_lift(sqlite_db):
    tok = await paused_and_left(auto_pickup=True)
    assert await gate() == "paused"
    await resume("dot", tok)
    assert await gate() is None


async def test_another_executor_gets_the_former_refusal(sqlite_db):
    tok = await paused_and_left()
    with pytest.raises(tasks.StaleLease):
        await resume("codex", tok)
    assert (await pauses())[BY_HOLDER] is True and not await events("resumed")


@pytest.mark.parametrize("agent", ["dot", "claude-duet", PAUSER])
async def test_a_live_lease_of_another_holder_is_left_alone(sqlite_db, agent):
    tok = await paused_and_left()
    taken = await tasks.claim(room=R, task_id=T, agent="codex", lease_seconds=600)
    with pytest.raises(tasks.StaleLease):
        await resume(agent, tok)
    after = await card()
    assert (after.lease_holder, after.fencing_token) == ("codex", taken["fencing_token"])
    assert (await pauses())[BY_HOLDER] is True
    # сам держатель снимает паузу под своей арендой, как и раньше
    await resume("codex", taken["fencing_token"])
    assert (await pauses())[BY_HOLDER] is False
    assert (await events("resumed"))[-1]["data"] == {"by": BY_HOLDER}


@pytest.mark.parametrize("agent", ["dot", "claude-duet", PAUSER])
async def test_the_owner_pause_stays_with_the_owner(sqlite_db, agent):
    tok = await paused_and_left()
    await owner_actions.pause_by_owner(room=R, task_id=T, reason="стоп")
    with pytest.raises(OwnerBlock):
        await resume(agent, tok)
    assert await pauses() == {BY_HOLDER: True, BY_OWNER: True}
    await owner_actions.resume_by_owner(room=R, task_id=T, reason="дальше")
    await resume(agent, tok)
    assert await pauses() == {BY_HOLDER: False, BY_OWNER: False}


async def test_an_owner_question_stays_with_the_owner(sqlite_db):
    tok = await claimed()
    await questions.ask(room=R, task_id=T, agent=PAUSER, fencing_token=tok, question="?")
    await task_progress.set_state(room=R, task_id=T, agent=PAUSER, fencing_token=tok,
                                  state="paused", reason="жду ответ")
    await mutate(lease_holder=None, lease_until=None)
    with pytest.raises(OwnerBlock):
        await resume("dot", tok)
    assert (await pauses())[BY_HOLDER] is True


async def test_an_owner_wait_stays_with_the_owner(sqlite_db):
    tok = await claimed()
    await wait(room=R, task_id=T, agent=PAUSER, fencing_token=tok, until_seconds=3600,
               reason="жду решения", decision_owner="owner")
    await task_progress.set_state(room=R, task_id=T, agent=PAUSER, fencing_token=tok,
                                  state="paused", reason="жду решения")
    await mutate(lease_holder=None, lease_until=None)
    with pytest.raises(OwnerBlock):
        await resume("claude-duet", tok)
    assert (await pauses())[BY_HOLDER] is True


async def test_without_a_holder_pause_nothing_is_written(sqlite_db):
    tok = await claimed()
    await mutate(status="open", lease_holder=None, lease_until=None)
    with pytest.raises(tasks.StaleLease):
        await resume("dot", tok)
    assert not await events("resumed")


async def test_a_closed_card_is_not_resumed(sqlite_db):
    tok = await paused_and_left(status="done")
    with pytest.raises(tasks.StaleLease):
        await resume("dot", tok)
    assert not await events("resumed")


@pytest.mark.parametrize("state", ["unblocked", "paused", "blocked", "review"])
async def test_only_resumed_works_without_a_lease(sqlite_db, state):
    tok = await paused_and_left()
    with pytest.raises(tasks.StaleLease):
        await task_progress.set_state(room=R, task_id=T, agent="dot", fencing_token=tok,
                                      state=state, reason=REASON)
    assert (await pauses())[BY_HOLDER] is True


async def test_an_expired_lease_of_the_pauser_does_not_stop_studio_accounts(sqlite_db):
    tok = await claimed_and_paused()
    await mutate(lease_until=utc_naive_now() - timedelta(seconds=5))
    await resume("dot", tok)
    after = await card()
    assert (await pauses())[BY_HOLDER] is False
    assert (after.lease_holder, after.fencing_token, after.status) == (PAUSER, tok, "in_progress")


async def test_the_short_update_lifts_the_pause_the_same_way(sqlite_db):
    tok = await paused_and_left(auto_pickup=False)
    changed = await task_change.change(
        room=R, task_id=T, agent="claude-duet", fencing_token=tok,
        state={"state": "resumed", "reason": REASON})
    assert changed.task["status"] == "open" and changed.task["auto_pickup"] is False
    assert (await pauses())[BY_HOLDER] is False
    assert (await events("resumed"))[-1]["data"]["actor"] == "claude-duet"


async def test_the_short_update_with_other_steps_keeps_the_lease_rule(sqlite_db):
    tok = await paused_and_left()
    with pytest.raises(tasks.StaleLease):
        await task_change.change(room=R, task_id=T, agent="dot", fencing_token=tok,
                                 state={"state": "resumed", "reason": REASON},
                                 progress={"result": "готово"})
    assert (await pauses())[BY_HOLDER] is True
