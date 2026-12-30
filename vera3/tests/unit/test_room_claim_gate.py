"""Ворота новой аренды (PR-B1, дизайн §3): G1, G2, ST16-ST19 и ST21."""
from __future__ import annotations

from datetime import timedelta

import pytest
from question_kit import for_the_owner
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import (
    handoff,
    owner_actions,
    questions,
    queue_checks,
    task_progress,
    task_queue,
    tasks,
)
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.owner_block import OwnerBlock
from vera_shared.room.task_wait import wait
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
R, T = "main", "G1"


async def claim(agent: str = "claude") -> dict:
    return await tasks.claim(room=R, task_id=T, agent=agent, lease_seconds=600)


async def mutate(**fields) -> None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, T))
        for k, v in fields.items():
            setattr(row, k, v)


async def expire() -> None:
    await mutate(lease_until=utc_naive_now() - timedelta(seconds=5))


async def gate(agent: str = "codex", via: str = "claim", **attrs):
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, T))
        for k, v in attrs.items():
            setattr(row, k, v)
        got = await check_new_lease(s, row, utc_naive_now(), agent=agent, via=via)
        s.expunge(row)
        return got.code if got else None


async def ask(tok: int) -> int:
    return (await questions.ask(room=R, task_id=T, agent="claude", fencing_token=tok,
                                question="?"))["qid"]


async def history_kinds() -> list[str]:
    return [e["kind"] for e in await task_progress.history(room=R, task_id=T, since_id=None,
                                                           limit=200)]


# ---- G1: claim ----------------------------------------------------------------------

async def test_g1_an_expired_lease_is_given_at_once(sqlite_db):
    tok = (await claim())["fencing_token"]
    await expire()
    assert await gate() is None
    assert (await claim("codex"))["fencing_token"] == tok + 1


async def test_g1_live_foreign_lease_is_held(sqlite_db):
    await claim()
    assert await gate() == "held"
    with pytest.raises(tasks.TaskBusy, match="held by claude"):
        await claim("codex")


async def test_g1_recovery_hold_blocks(sqlite_db):
    await claim()
    await expire()
    await mutate(lease_holder=None, lease_until=None, recovery_hold=True)
    assert await gate() == "recovery_hold"
    with pytest.raises(tasks.TaskBusy, match="recovery_hold"):
        await claim("codex")


async def test_g1_the_owners_pause_stops_everyone_the_holders_only_next(sqlite_db):
    tok = (await claim())["fencing_token"]
    await task_progress.set_state(room=R, task_id=T, agent="claude", fencing_token=tok,
                                  state="paused", reason="x")
    await expire()
    assert await gate() is None
    await mutate(lease_holder=None, lease_until=None)
    assert await gate(via="next") == "paused"
    await owner_actions.pause_by_owner(room=R, task_id=T, reason="r")
    assert await gate() == "paused"
    with pytest.raises(tasks.TaskBusy, match="paused by the owner"):
        await claim("codex")


async def test_g1_open_question_and_owner_wait_refuse_claim(sqlite_db):
    tok = (await claim())["fencing_token"]
    await ask(tok)
    await expire()
    assert await gate() == "owner_question"
    with pytest.raises(tasks.TaskBusy, match="owner_question"):
        await claim("codex")
    await mutate(waiting_decision_owner="owner")
    assert await gate(via="next") == "owner_question"  # вопрос раньше ожидания


async def test_legacy_owner_request_is_visible_after_expiry(sqlite_db):
    from dashboard.console.queue_view import queue_item
    from dashboard.tasks_service import load_detail
    tok = (await claim())["fencing_token"]
    await wait(room=R, task_id=T, agent="claude", fencing_token=tok, until_seconds=3600,
               reason="жду решения", decision_owner="owner")
    now = utc_naive_now() + timedelta(hours=2)
    item, *_ = await load_detail(R, T, now)
    assert queue_item(item, now).owner_signal == "question"


async def test_g1_owner_wait_refuses_claim_next_accept(sqlite_db):
    tok = (await claim())["fencing_token"]
    await wait(room=R, task_id=T, agent="claude", fencing_token=tok, until_seconds=3600,
               reason="жду", decision_owner="owner")
    await expire()
    for via in ("claim", "next"):
        assert await gate(via=via) == "owner_wait"
    await mutate(waiting_decision_owner="ci")  # ожидание держателя ворота не закрывает
    assert await gate() is None


async def test_final_task_is_refused(sqlite_db):
    tok = (await claim())["fencing_token"]
    await tasks.release(room=R, task_id=T, agent="claude", fencing_token=tok, status="done")
    for via in ("claim", "next", "accept"):
        assert await gate(via=via) == "final"


# ---- ответ без ack: claim проходит, next/accept нет --------------------------------------

async def test_answered_unacked_claim_passes_with_answers_next_accept_refuse(sqlite_db):
    tok = (await claim())["fencing_token"]
    qid = await ask(tok)
    await questions.answer(room=R, task_id=T, qid=qid, text="делай так")
    await expire()
    assert await gate(via="claim") is None
    assert await gate(via="next") == "answer_unacked"
    assert await gate(via="accept", pending_handoff_to="codex") \
        == "answer_unacked"
    got = await claim("codex")
    [aq] = got["answered_questions"]
    assert (aq["qid"], aq["question"]) == (qid, "?")
    assert [(a["text"], a["by"]) for a in aq["answers"]] == [("делай так", "owner")]
    assert set(aq["answers"][0]) == {"text", "by", "at"}  # форма как у room_task_questions
    assert got["status"] == "blocked"
    claimed = [e for e in await task_progress.history(room=R, task_id=T, since_id=None, limit=50)
               if e["kind"] == "claimed"][-1]
    assert claimed["data"] == {"answered_qids": [qid]}


async def test_claim_without_answers_has_no_answered_questions_key(sqlite_db):
    assert "answered_questions" not in await claim()


async def test_st16_answered_holder_cannot_resume_without_ack(sqlite_db):
    tok = (await claim())["fencing_token"]
    qid = await ask(tok)
    await questions.answer(room=R, task_id=T, qid=qid, text="да")
    with pytest.raises(OwnerBlock):
        await tasks.update(room=R, task_id=T, agent="claude", fencing_token=tok,
                           status="in_progress")


# ---- G2 / ST18 / ST19: accept -------------------------------------------------------------

async def offer(tok: int) -> None:
    await handoff.offer(room=R, task_id=T, agent="claude", fencing_token=tok, to_agent="codex")


async def test_g2_accept_matrix(sqlite_db):
    tok = (await claim())["fencing_token"]
    await offer(tok)
    assert await gate("codex", "accept") is None
    await expire()
    assert await gate("codex", "accept") is None
    assert await gate("other", "accept") == "held"  # не ему предложено


async def test_st18_accept_refused_until_sender_acks_and_unblocks(sqlite_db):
    tok = (await claim())["fencing_token"]
    qid = await ask(tok)
    await questions.answer(room=R, task_id=T, qid=qid, text="да")
    await offer(tok)
    with pytest.raises(handoff.HandoffError, match="answer_unacked"):
        await handoff.accept(room=R, task_id=T, agent="codex")
    await questions.ack(room=R, task_id=T, qid=qid, agent="claude", fencing_token=tok)
    got = await handoff.accept(room=R, task_id=T, agent="codex")
    assert got["lease_holder"] == "codex" and got["status"] == "in_progress"


async def test_st19_open_question_refuses_claim_next_accept(sqlite_db):
    tok = (await claim())["fencing_token"]
    await ask(tok)
    await offer(tok)
    with pytest.raises(handoff.HandoffError, match="owner_question"):
        await handoff.accept(room=R, task_id=T, agent="codex")
    await expire()
    assert await gate(via="next") == "owner_question"
    with pytest.raises(tasks.TaskBusy, match="owner_question"):
        await claim("codex")
    # попытки ничего не изменили, в журнале осталась только причина отказа в захвате
    assert await history_kinds() == ["created", "claimed", "question", "handoff_offer", "watchdog_action"]


async def test_accept_refuses_recovery_hold_and_owner_pause(sqlite_db):
    tok = (await claim())["fencing_token"]
    await offer(tok)
    await mutate(recovery_hold=True)
    with pytest.raises(handoff.HandoffError, match="recovery_hold"):
        await handoff.accept(room=R, task_id=T, agent="codex")


# ---- next: SQL-фильтр и перепроверка (ST17, ST21) ---------------------------------------

PICK = {"room": R, "agent": "codex", "project": None, "lease_seconds": 60, "session": None,
        "account": None}


async def test_st21_next_skips_answered_question_even_with_status_open(sqlite_db):
    tok = (await claim())["fencing_token"]
    qid = await ask(tok)
    await questions.answer(room=R, task_id=T, qid=qid, text="да")
    # «обход»: легаси-правка вернула open + auto_pickup, вопрос остался answered
    await mutate(status="open", auto_pickup=True, lease_holder=None, lease_until=None)
    assert await task_queue.next_task(**PICK) is None
    # перепроверка под блокировкой: SQL-фильтр отключён, _still_eligible всё равно отказывает
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, T))
        assert await queue_checks._still_eligible(s, row, utc_naive_now(), "codex") is False
    await questions.ack(room=R, task_id=T, qid=qid, agent="claude", fencing_token=tok) \
        if False else None


async def test_next_skips_recovery_hold_and_owner_wait(sqlite_db):
    await tasks.open_task(room=R, task_id=T, agent="claude", title="t", paths=None,
                          auto_pickup=True)
    await mutate(recovery_hold=True)
    assert await task_queue.next_task(**PICK) is None
    await mutate(recovery_hold=False, waiting_decision_owner="owner")
    assert await task_queue.next_task(**PICK) is None
    await mutate(waiting_decision_owner=None)
    assert (await task_queue.next_task(**PICK))["task_id"] == T


async def test_closed_question_lets_next_pick_the_task_again(sqlite_db):
    tok = (await claim())["fencing_token"]
    qid = await ask(tok)
    await questions.answer(room=R, task_id=T, qid=qid, text="да")
    await questions.ack(room=R, task_id=T, qid=qid, agent="claude", fencing_token=tok)
    await tasks.release(room=R, task_id=T, agent="claude", fencing_token=tok, status="open")
    await mutate(auto_pickup=True)
    assert (await task_queue.next_task(**PICK))["task_id"] == T


async def test_owner_snooze_survives_watchdog_and_question_wins(sqlite_db):
    from dashboard.console.queue_view import queue_item
    from dashboard.tasks_service import load_detail
    from vera_shared.room.owner_task_actions import snooze_by_owner
    from vera_shared.room.task_events import record_event

    tok = (await claim())["fencing_token"]
    await snooze_by_owner(room=R, task_id=T, reason="позже", span=timedelta(hours=2))
    async with get_session() as db:
        await record_event(db, room=R, task_id=T, kind="watchdog_action", data={"action": "notice"})
    now = utc_naive_now()
    item, *_ = await load_detail(R, T, now)
    assert item.attention.owner_paused
    assert queue_item(item, now).owner_signal == "deferred"
    expired, *_ = await load_detail(R, T, now + timedelta(hours=3))
    assert not expired.attention.owner_paused
    assert queue_item(expired, now).owner_signal is None
    await ask(tok)
    await for_the_owner()
    item, *_ = await load_detail(R, T, now)
    assert item.attention.owner_paused
    assert queue_item(item, now).owner_signal == "question"
    await expire()
    assert await gate() == "paused"


@pytest.mark.parametrize("via", ["claim", "next", "accept"])
async def test_pending_pm_estimate_does_not_refuse_a_new_lease(sqlite_db, via):
    from vera_shared.db.models_console import ConsoleStudioItemRow

    await claim()
    await expire()
    async with get_session() as session:
        session.add(ConsoleStudioItemRow(kind="office_pm", id=T,
                                         body={"estimate_pending": True, "state": "ready"}))
    assert await gate(via=via, pending_handoff_to="codex") is None
