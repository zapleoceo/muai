"""Anonymous fixtures for prompt volume. No live channels."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import rapid, repo, worker
from dashboard.console.studio_team import state as st
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from vera_shared.inbox.clarification import KIND, answer_clarification, owner_answer
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _ready():
    await configure()
    await st.put("inbox", "recovery", {"since": (utc_naive_now() - timedelta(minutes=1)).isoformat()})


def _message(n, signal="task", *, source="telegram", chat=99, sender="a@example.invalid", **extra):
    meta = {"from": sender} if source == "gmail" else {"chat_id": chat}
    r = event(n, source=source, meta=meta, project="other", action=False, importance=10, **extra)
    r.triage_metadata["signals"] = [{"type": signal}] if signal else []
    return r


async def _run(n):
    agent = AsyncMock()
    await rapid.process_event(await lease(n), agent=agent)
    agent.assert_not_awaited()
    return await st.find(KIND, str(n))


@pytest.mark.parametrize("source", ["telegram", "whatsapp", "gmail"])
async def test_notification_group_is_scoped_and_answers_stay_separate(sqlite_db, source):
    await _ready()
    await add(sqlite_db, _message(1, source=source), _message(2, source=source),
              _message(3, source=source, account="separate"),
              _message(4, source=source, chat=101, sender="other@example.invalid"),
              _message(5, "anomaly", source=source))
    assert (await _run(1))["delivery"] == "pending"
    repeat = await _run(2)
    assert repeat["delivery"] == "manual" and repeat["grouped_with"] == "1"
    assert "example.invalid" not in str(repeat)
    for ident in (3, 4, 5):
        assert (await _run(ident))["delivery"] == "pending"
    async with sqlite_db() as db:
        assert await answer_clarification(db, 1, "personal")
    assert await owner_answer(2) is None
    assert (await st.find(KIND, "2"))["status"] == "open"
    await add(sqlite_db, _message(6, source=source))
    assert (await _run(6))["delivery"] == "pending"


async def test_simple_messages_and_pending_wait_for_triage(sqlite_db):
    await _ready()
    await add(sqlite_db, _message(1, None), _message(2, "event"), _message(3, "news"),
              _message(4, None, status="processing"), _message(5, "offer"))
    for ident in (1, 2, 3, 5):
        assert not await _run(ident)
        receipt = await st.find(repo.RECEIPT, str(ident))
        assert receipt["decision"] == "memory" and not receipt.get("review")
    assert not await _run(4)
    assert (await st.find(repo.RECEIPT, "4"))["decision"] == "pending"
    async with sqlite_db() as db:
        (await db.get(repo.E, 4)).triage_status = "done"
    await worker.tick()
    assert (await st.find(repo.RECEIPT, "4"))["decision"] == "memory"
    assert not await st.rows(KIND)


async def test_inconsistent_or_actionable_messages_are_never_quiet(sqlite_db):
    await _ready()
    conflict = _message(1, "news")
    conflict.content_text = "Vera и Office"
    conflict.metadata_["bulk"] = True
    direct = _message(2, None)
    direct.content_text = "Проверьте заявку, пожалуйста"
    due = _message(3, "event")
    due.triage_metadata["signals"][0]["date"] = "2030-01-02"
    await add(sqlite_db, conflict, direct, due, _message(4, "question"), _message(5, "decision"))
    for ident in (1, 2, 3, 4, 5):
        question = await _run(ident)
        assert question["status"] == "open"
        assert (await st.find(repo.RECEIPT, str(ident)))["review"]
        if ident in (1, 4):
            assert question["delivery"] == "pending"
    assert (await st.find(KIND, "3"))["delivery"] == "manual"
    assert (await st.find(KIND, "5"))["delivery"] == "manual"
