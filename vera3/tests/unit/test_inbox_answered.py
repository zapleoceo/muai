"""A message that the owner has already answered must not keep waiting for a reply."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import answered
from dashboard.console.studio_team import state as st
from test_inbox_dispatch import add, event
from vera_shared.inbox import event_repo as repo
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
OWN = {"author_role": "self"}
CHAT = {"chat_id": 7, "chat_type": "user"}
GROUP = {"chat_id": -7, "msg_id": 5, "is_group": True}


async def _waiting(sqlite_db, meta, reply, *, account="a", **receipt):
    now = utc_naive_now()
    await add(sqlite_db, event(1, meta=meta, account="a", at=now - timedelta(hours=2)),
              event(2, meta=reply, account=account, at=now - timedelta(hours=1)))
    await st.put(repo.RECEIPT, "1", {"decision": "memory", "dispatcher_reaction": "reply_needed", "task_id": None,
                                     "reason": "Агент: черновик", "at": st.clock(), **receipt})
    assert await answered.settle_answered() == ""
    return await st.require(repo.RECEIPT, "1")


@pytest.mark.parametrize("meta,reply,closed", [
    (CHAT, {**CHAT, **OWN}, True),
    (CHAT, CHAT, False),
    (CHAT, {**CHAT, "chat_id": 8, **OWN}, False),
    # Talking in a group is not an answer to one of its messages.
    (GROUP, {"chat_id": -7, **OWN}, False),
    (GROUP, {"chat_id": -7, "reply_to_msg_id": 5, **OWN}, True),
])
async def test_only_the_owners_later_message_closes_the_reply(sqlite_db, meta, reply, closed):
    receipt = await _waiting(sqlite_db, meta, reply)
    assert (receipt["dispatcher_reaction"] == "no_action") is closed
    assert (receipt["reason"] == answered.REASON) is closed


async def test_other_decisions_and_accounts_stay(sqlite_db):
    receipt = await _waiting(sqlite_db, CHAT, {**CHAT, **OWN}, account="b")
    assert receipt["dispatcher_reaction"] == "reply_needed"
    await st.put(repo.RECEIPT, "1", {**receipt, "review": True})
    assert not answered._waiting(await st.require(repo.RECEIPT, "1"))
