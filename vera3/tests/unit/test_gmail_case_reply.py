"""A Gmail follow-up and a received copy of an already sent answer are one case."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.studio_team import state as st
from ingestor_gmail.message_parse import _format_event
from sqlalchemy import select
from test_inbox_dispatch import event
from test_inbox_recovery import configure, lease
from test_owner_reply_context import as_row, asks
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid import (
    case_links,
    gmail_copy,
    handover,
    handover_repeat,
    owner_question,
    owner_reply,
    rapid,
)
from vera_shared.timeutil import utc_naive_now

FIRST = "alpha@example.test"
SECOND = "beta@example.test"
NOW = utc_naive_now()


def letter(ident, *, account=FIRST, sender=SECOND, to=FIRST, thread="a", parent=None,
           own=False, message=None, body="Synthetic request", topics=("design",)):
    row = event(ident, source="gmail", account=account, at=NOW + timedelta(seconds=ident), meta={
        "thread_id": thread, "message_id": message or f"<{ident}@example.test>", "in_reply_to": parent,
        "from": sender, "to": to, "direction": "sent" if own else "received",
        "author_role": "self" if own else "counterparty", "gmail_sent": own,
    })
    row.content_text = body
    row.triage_metadata = {"topics": list(topics)}
    return row


def data(item):
    return {**as_row(item), "project": item.project, "status": item.triage_status, "importance": item.importance}


@pytest.mark.asyncio
async def test_owner_sent_before_cards_and_cross_mailbox_received_copy(sqlite_db, monkeypatch):
    parent = letter(1)
    child = letter(2, parent="<1@example.test>", body="Уточнение к этой же карточке: нужен один выбор.",
                   topics=("noise-one", "noise-two"))
    sent = letter(3, sender=FIRST, to=SECOND, own=True, parent="<2@example.test>", body="Выбираю серый.")
    copy = letter(4, account=SECOND, sender=FIRST, to=SECOND, thread="b", parent="<2@example.test>",
                  message="<3@example.test>", body="Выбираю серый.")
    unrelated = letter(5, parent="<1@example.test>", body="Новая просьба: купи книгу.", topics=("books",))
    request = AsyncMock()
    monkeypatch.setattr(owner_question, "request_clarification", request)
    async with sqlite_db() as db:
        db.add_all([parent, child, sent, copy, unrelated])
        await db.flush()
        assert case_links.reply_link(data(parent), data(child))
        assert not case_links.reply_link(data(parent), data(unrelated))
        assert await owner_reply.find(db, data(parent)) == 3
        assert await owner_reply.find(db, data(child)) == 3
        assert await owner_reply.find(db, data(unrelated)) is None
        assert await gmail_copy.find(db, data(copy)) == 3
        for item in [parent, child]:
            row, result = data(item), asks()
            if item is child:
                row["_unplaced"] = True
            assert await handover.outcome(db, {}, row, result, "ask") == handover.OWNER
            if not await handover.open_repeat(db, row):
                await handover.open_card(db, row, result, handover.OWNER)
        await db.flush()
        card, = await db.scalars(select(RoomTaskRow))
        assert card.status == "open"
        assert {ref["ref"] for ref in card.refs if ref["kind"] == "event"} == {"1", "2", "3", "4"}
        assert await handover_repeat.link_copy(db, data(copy), 3) == card.task_id
        assert not await handover.open_repeat(db, data(unrelated))
    agent = AsyncMock()
    result = await rapid._reaction(data(copy), 5, agent)
    assert result["_owner_copy_event"] == 3 and result["route"] == "memory"
    agent.assert_not_awaited()
    await configure()
    no_read = AsyncMock()
    monkeypatch.setattr(rapid.mark_read, "after_decision", no_read)
    await rapid.process_event(await lease(4), agent=agent)
    receipt = await st.find(repo.RECEIPT, "4")
    assert receipt["decision"] == "memory" and receipt["owner_reply_event"] == 3
    assert receipt["task_id"] == card.task_id and receipt["dispatcher_reaction"] == "no_action"
    no_read.assert_not_called()
    agent.assert_not_awaited()
    request.assert_not_awaited()


@pytest.mark.parametrize("change", [{"body": "Other body"}, {"sender": "stranger@example.test"},
                                    {"parent": "<99@example.test>"}, {"to": FIRST}])
def test_copy_does_not_match_only_on_message_id(change):
    sent = letter(3, sender=FIRST, to=SECOND, own=True, parent="<2@example.test>", body="Answer")
    values = {"account": SECOND, "sender": FIRST, "to": SECOND, "thread": "b", "parent": "<2@example.test>",
              "message": "<3@example.test>", "body": "Answer"}
    copy = letter(4, **(values | change))
    assert not gmail_copy.matches(data(sent), data(copy))


def test_sender_header_alone_does_not_prove_provider_sent():
    mail = {"id": "synthetic", "payload": {"headers": [{"name": "From", "value": FIRST}]}}
    assert _format_event(FIRST, mail)["metadata_"]["gmail_sent"] is False
    assert _format_event(FIRST, {**mail, "labelIds": ["SENT"]})["metadata_"]["gmail_sent"] is True
    sent = letter(3, sender=FIRST, to=SECOND, own=True, parent="<2@example.test>", body="Answer")
    copy = letter(4, account=SECOND, sender=FIRST, to=SECOND, thread="b", parent="<2@example.test>",
                  message="<3@example.test>", body="Answer")
    sent.metadata_["gmail_sent"] = False
    assert not gmail_copy.matches(data(sent), data(copy))
